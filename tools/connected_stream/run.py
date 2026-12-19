"""Run a Crank program over one explicitly granted TCP stream."""
import argparse
from contextlib import ExitStack, contextmanager
import errno
import ipaddress
import math
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from crank_lang.interpreter._network_policy import _NetworkPolicy
from crank_lang.ir.ir import lower
from crank_lang.semantics.host_uses import HostUses

CHUNK = 65536


def endpoint(text):
    host, sep, port = text.rpartition(':')
    if (not sep or not port.isascii() or not port.isdecimal() or port.startswith('0')
            or len(port) > 5 or int(port) > 65535):
        raise ValueError('expected a numeric endpoint with a port from 1 to 65535')
    if '%' in host:
        raise ValueError('scoped endpoints are unsupported')
    if host.startswith('[') and host.endswith(']'):
        address = ipaddress.IPv6Address(host[1:-1])
        if address.ipv4_mapped is not None:
            raise ValueError('mapped IPv6 endpoints require separate IPv4 authority')
    else:
        address = ipaddress.IPv4Address(host)
    if address.is_unspecified:
        raise ValueError('wildcard addresses are unsupported')
    return address.packed + int(port).to_bytes(2, 'big')


def peer_grant(text):
    return _NetworkPolicy(outbound=[endpoint(text)])


def check_tcp(stream):
    if (stream.family not in (socket.AF_INET, socket.AF_INET6)
            or stream.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_STREAM):
        raise ValueError('expected an Internet TCP socket')
    # Also refuse non-TCP stream protocols on hosts with protocol introspection.
    if (hasattr(socket, 'SO_PROTOCOL')
            and stream.getsockopt(socket.SOL_SOCKET, socket.SO_PROTOCOL) != socket.IPPROTO_TCP):
        raise ValueError('expected TCP')
    stream.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY)


def wire(stream, address):
    host, port, *extra = address
    if extra and extra != [0, 0]:
        raise PermissionError('scoped or flow-labelled endpoint')
    return socket.inet_pton(stream.family, host) + port.to_bytes(2, 'big')


def check_peer(stream, policy):
    check_tcp(stream)
    return policy.connect(wire(stream, stream.getpeername()))


@contextmanager
def outbound_stream(destination, policy, timeout):
    # Use the exact numeric bytes the policy checked. No DNS or fallback.
    remote = policy.connect(destination)
    family = socket.AF_INET if len(remote) == 6 else socket.AF_INET6
    address = socket.inet_ntop(family, remote[:-2])
    port = int.from_bytes(remote[-2:], 'big')
    with socket.socket(family, socket.SOCK_STREAM, socket.IPPROTO_TCP) as stream:
        stream.settimeout(timeout)
        stream.connect((address, port))
        stream.setblocking(False)
        if check_peer(stream, policy) != remote:
            raise PermissionError('connected peer differs from the requested address')
        yield stream


def check_listener(stream):
    check_tcp(stream)
    try:
        if stream.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN):
            return
    except OSError as exc:
        # Darwin defines SO_ACCEPTCONN but can reject the query. Refuse an
        # already connected stream here. Only a successful accept can hand a
        # connection to the guest, after checking both local and peer grants.
        if exc.errno != errno.ENOPROTOOPT:
            raise
        try:
            stream.getpeername()
        except OSError as peer_error:
            if peer_error.errno == errno.ENOTCONN:
                return
            raise
    raise ValueError('expected a listening TCP socket')


def read_share(available, read, deadline):
    """Read one bounded socket.share record from a private, EOF-terminated pipe."""
    record = bytearray()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('socket handoff timed out')
        try:
            count = available()
        except BrokenPipeError:
            break
        if not count:
            time.sleep(min(remaining, 0.01))
            continue
        if len(record) + count > 4096:
            raise ValueError('oversized socket handoff')
        chunk = read(count)
        if not chunk:
            raise ValueError('truncated socket handoff')
        record.extend(chunk)
    if not record:
        raise ValueError('empty socket handoff')
    return bytes(record)


def shared_socket(deadline):
    # CPython on Windows. The parent targets this process with socket.share(pid)
    # and writes the record on a dedicated pipe. Never parse a socket handle.
    import _winapi
    import msvcrt

    handle = msvcrt.get_osfhandle(0)
    msvcrt.setmode(0, os.O_BINARY)
    record = read_share(lambda: _winapi.PeekNamedPipe(handle)[0], lambda n: os.read(0, n), deadline)
    return socket.fromshare(record)


@contextmanager
def granted_stream(fd, peer, accept_local, timeout, shared_mode=None):
    deadline = time.monotonic() + timeout
    if shared_mode is None:
        inherited = socket.socket(fileno=fd)
    else:
        inherited = shared_socket(deadline)
    with inherited:
        inherited.set_inheritable(False)
        if accept_local is None:
            check_peer(inherited, peer_grant(peer))
            try:
                yield inherited
            finally:
                # The threaded relay changes the shared Winsock blocking mode.
                if shared_mode is not None:
                    inherited.setblocking(shared_mode == 'blocking')
            return

        local, remote = endpoint(accept_local), endpoint(peer)
        if len(local) != len(remote):
            raise ValueError('listener and peer must use the same address family')
        check_listener(inherited)
        policy = _NetworkPolicy(local=[local], peers=[remote])
        listener = policy.listener(local, wire(inherited, inherited.getsockname()))
        # Both O_NONBLOCK and Winsock FIONBIO affect the passing process.
        # Windows cannot query FIONBIO, so the parent supplies its original mode.
        with ExitStack() as resources:
            blocking = os.get_blocking(fd) if shared_mode is None else shared_mode == 'blocking'
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('socket setup timed out')
                inherited.settimeout(remaining)
                accepted, address = inherited.accept()
                resources.enter_context(accepted)
            finally:
                if shared_mode is None:
                    os.set_blocking(fd, blocking)
                else:
                    inherited.setblocking(blocking)
            inherited.close()
            if wire(accepted, accepted.getsockname()) != listener.local:
                raise PermissionError('accepted local endpoint differs')
            listener.accept(wire(accepted, address))
            listener.accept(wire(accepted, accepted.getpeername()))
            yield accepted


def program(path, target):
    _, checker, diagnostics, _ = compile_path(path, target=target)
    if diagnostics:
        raise ValueError(f'{diagnostics[0].code}: {diagnostics[0].message}')
    checker.program_only = True
    checker.include_tests = False
    typed = lower(checker)
    if 'main' not in typed.functions:
        raise ValueError('a main function is required')
    graph = HostUses(typed)
    used = {effect for fn in graph.reachable(['main']) for effect in graph.direct(fn)[0]}
    denied = used - {'input', 'output'}
    if denied or typed.source_native_only_token is not None:
        raise PermissionError('stream programs may only use input and output: ' +
                              ', '.join(sorted(denied) or ['native-only feature']))
    return typed


def command(path, backend, folder):
    if backend == 'interpreter':
        return [sys.executable, '-I', HERE / 'interpret.py', path]
    target = 'native' if backend == 'native' else 'wasm'
    typed = program(path, target)
    if backend == 'direct-wasm':
        from crank_lang.backends.direct_wasm.direct_wasm import build
        build(typed, folder)
    else:
        from crank_lang.backends.c.backend import build
        if backend == 'native':
            from crank_lang.backends.c.native_build import host_target
            build(typed, folder, target='native')
            return [folder / host_target().program_name]
        build(typed, folder, target='wasm')
    return ['node', HERE / 'stream.mjs', (ROOT / 'runtime/js/wasm-runtime.mjs').as_uri(), folder]


class RequestBody:
    """Finish the TCP write side after exactly the configured guest byte count."""

    def __init__(self, stream, size):
        self.stream = stream
        self.left = size
        if size == 0:
            stream.shutdown(socket.SHUT_WR)

    def capacity(self):
        # After shutdown, probe guest stdout for EOF or one forbidden extra byte.
        return CHUNK if self.left is None else min(CHUNK, self.left or 1)

    def check(self, data):
        if self.left is None:
            return
        if data and self.left == 0:
            raise ValueError('guest output exceeds --request-bytes')
        if not data and self.left:
            raise ValueError('guest output shorter than --request-bytes')

    def sent(self, count):
        # Count only bytes accepted by TCP, including short sends.
        if self.left is not None:
            self.left -= count
            if self.left == 0:
                try:
                    self.stream.shutdown(socket.SHUT_WR)
                except BlockingIOError as exc:
                    # Only recv/send readiness races can be retried by the poll loop.
                    raise ConnectionError('cannot finish TCP request') from exc


def relay(stream, child, timeout, idle_timeout=None, request_bytes=None):
    """Two independent, bounded queues. Never change the caller's socket mode."""
    start = time.monotonic()
    end = start + timeout
    idle_end = end if idle_timeout is None else start + idle_timeout

    def timeout_error():
        return TimeoutError('idle stream timed out' if idle_end < end else 'stream session timed out')

    def remaining():
        budget = min(end, idle_end) - time.monotonic()
        if budget <= 0:
            raise timeout_error()
        return budget

    source, sink = child.stdout.fileno(), child.stdin.fileno()
    os.set_blocking(source, False)
    os.set_blocking(sink, False)
    request = RequestBody(stream, request_bytes)
    incoming = outgoing = b''
    while True:
        budget = remaining()
        if child.stdout.closed and not outgoing:
            try:
                return child.wait(timeout=budget)
            except subprocess.TimeoutExpired:
                raise timeout_error() from None
        poll = select.poll()
        events = 0
        if not child.stdin.closed and not incoming:
            events |= select.POLLIN
        if outgoing:
            events |= select.POLLOUT
        if events:
            poll.register(stream, events)
        if not child.stdout.closed and not outgoing:
            poll.register(source, select.POLLIN)
        if incoming:
            poll.register(sink, select.POLLOUT)
        ready = poll.poll(min(1000, math.ceil(budget * 1000)))
        # A late wakeup must not let newly available bytes revive an expired session.
        remaining()
        for fd, flags in ready:
            try:
                if fd == source:
                    outgoing = os.read(source, request.capacity())
                    request.check(outgoing)
                    if not outgoing:
                        child.stdout.close()
                elif fd == sink:
                    try:
                        incoming = incoming[os.write(sink, incoming):]
                    except BrokenPipeError:
                        child.stdin.close()
                        incoming = b''
                else:
                    if outgoing and flags & (select.POLLOUT | select.POLLERR | select.POLLHUP):
                        sent = stream.send(outgoing, socket.MSG_DONTWAIT)
                        if not sent:
                            raise ConnectionError('no progress writing to peer')
                        request.sent(sent)
                        outgoing = outgoing[sent:]
                        if idle_timeout is not None:
                            idle_end = time.monotonic() + idle_timeout
                    if events & select.POLLIN and flags & (select.POLLIN | select.POLLERR | select.POLLHUP):
                        incoming = stream.recv(CHUNK, socket.MSG_DONTWAIT)
                        if not incoming:
                            child.stdin.close()
                        elif idle_timeout is not None:
                            idle_end = time.monotonic() + idle_timeout
            except BlockingIOError:
                continue


def threaded_relay(stream, child, timeout, idle_timeout=None, request_bytes=None):
    """Relay one owned connection where socket polling cannot include pipes.

    Each pump holds at most one chunk. Killing the guest releases blocking pipe
    I/O. Short socket waits bound cleanup even when the peer never sends EOF.
    """
    import threading

    start = time.monotonic()
    end = start + timeout
    idle_end = end if idle_timeout is None else start + idle_timeout
    stopped = threading.Event()
    lock = threading.Lock()
    errors = []
    stream.settimeout(0.2)

    def remaining(progress=False):
        nonlocal idle_end
        with lock:
            now = time.monotonic()
            if now >= min(end, idle_end):
                raise TimeoutError('idle stream timed out' if idle_end < end else 'stream session timed out')
            if progress and idle_timeout is not None:
                idle_end = now + idle_timeout
            return min(end, idle_end) - now

    def receive():
        while not stopped.is_set():
            try:
                data = stream.recv(CHUNK)
            except TimeoutError:
                continue
            if not data:
                child.stdin.close()
                return
            remaining(progress=True)
            pending = memoryview(data)
            while pending and not stopped.is_set():
                try:
                    written = child.stdin.write(pending)
                except BrokenPipeError:
                    return
                if not written:
                    raise BrokenPipeError('no progress writing to guest')
                pending = pending[written:]

    def send():
        request = RequestBody(stream, request_bytes)
        while not stopped.is_set():
            data = child.stdout.read(request.capacity())
            request.check(data)
            if not data:
                child.wait()
                stopped.set()
                return
            pending = memoryview(data)
            while pending and not stopped.is_set():
                try:
                    sent = stream.send(pending)
                except TimeoutError:
                    continue
                if not sent:
                    raise ConnectionError('no progress writing to peer')
                request.sent(sent)
                remaining(progress=True)
                pending = pending[sent:]

    def pump(transfer):
        try:
            transfer()
        except Exception as exc:
            with lock:
                errors.append(exc)
            stopped.set()

    workers = []
    try:
        for transfer in (receive, send):
            worker = threading.Thread(target=pump, args=(transfer,))
            worker.start()
            workers.append(worker)
        while not stopped.wait(remaining()):
            # Progress since the wait began can move the idle deadline.
            pass
        if errors:
            raise errors[0]
        return child.returncode
    finally:
        stopped.set()
        if child.poll() is None:
            child.kill()
        for worker in workers:
            worker.join()


def stop(signum, frame):
    # Unwind the active session so the pipes, guest, socket and build directory
    # are released even when a supervisor stops only the host process.
    raise SystemExit(128 + signum)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('source', type=Path)
    transport = parser.add_mutually_exclusive_group(required=True)
    transport.add_argument('--fd', type=int, help='inherited TCP descriptor (POSIX only, 3 or higher)')
    transport.add_argument('--shared-socket', choices=('blocking', 'nonblocking'),
                           help='read socket.share bytes from stdin and restore this mode (Windows only)')
    transport.add_argument('--connect', help='connect once to this numeric IPv4:port or [IPv6]:port')
    parser.add_argument('--peer', required=True, help='exact IPv4:port or [IPv6]:port')
    parser.add_argument('--accept-local', help='accept once on a listener bound to this exact IP:port')
    parser.add_argument('--backend', choices=['interpreter', 'native', 'wasm', 'direct-wasm'], default='interpreter')
    parser.add_argument('--timeout', type=float, default=30, help='time limit in seconds for connection setup and again for the guest')
    parser.add_argument('--request-bytes', type=int, metavar='N',
                        help='send exactly N guest bytes, then half-close TCP output and keep receiving')
    parser.add_argument('--idle-timeout', type=float,
                        help='maximum seconds without TCP byte transfer during the guest session')
    args = parser.parse_args()
    if os.name == 'nt':
        if args.fd is not None:
            parser.error('Windows requires --shared-socket instead of --fd')
        transfer = threaded_relay
    elif os.name == 'posix' and hasattr(select, 'poll') and hasattr(socket, 'MSG_DONTWAIT'):
        if args.shared_socket is not None:
            parser.error('--shared-socket requires Windows')
        transfer = relay
    else:
        parser.error('requires Windows or POSIX with poll and MSG_DONTWAIT')
    if args.accept_local is not None and args.connect is not None:
        parser.error('--accept-local requires --fd or --shared-socket')
    # POSIX descriptors are signed C ints. Reject overflow before socket()
    # can truncate a large argument to a different inherited descriptor.
    if args.fd is not None and not 3 <= args.fd <= 2147483647:
        parser.error('use an fd between 3 and 2147483647')
    if args.request_bytes is not None and not 0 <= args.request_bytes < 1 << 64:
        parser.error('use a request size between 0 and 18446744073709551615 bytes')
    if not 0 < args.timeout <= 86400:
        parser.error('use a timeout in (0, 86400]')
    if args.idle_timeout is not None and not 0 < args.idle_timeout <= 86400:
        parser.error('use an idle timeout in (0, 86400]')
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        path = args.source.resolve()
        with ExitStack() as session:
            if args.connect is None:
                stream = session.enter_context(granted_stream(args.fd, args.peer, args.accept_local,
                                                              args.timeout, args.shared_socket))
            else:
                policy = peer_grant(args.peer)
                destination = policy.connect(endpoint(args.connect))
                # The interpreter normally checks the source in its child. Also
                # check here so a rejected program never triggers a connection.
                if args.backend == 'interpreter':
                    program(path, 'native')
            tmp = session.enter_context(tempfile.TemporaryDirectory(prefix='crank-stream-'))
            argv = command(path, args.backend, Path(tmp))
            if args.connect is not None:
                stream = session.enter_context(outbound_stream(destination, policy, args.timeout))
            with subprocess.Popen(argv, cwd=tmp, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  bufsize=0, close_fds=True) as child:
                try:
                    status = transfer(stream, child, args.timeout, args.idle_timeout, args.request_bytes)
                    return status if status >= 0 else 128 - status
                finally:
                    if child.poll() is None:
                        child.kill()
    except (OSError, ValueError, subprocess.SubprocessError, Fault) as exc:
        parser.exit(1, f'connected stream: {exc}\n')


if __name__ == '__main__':
    sys.exit(main())
