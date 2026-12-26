"""Run a Crank program over explicitly granted TCP streams, sequentially or in one bounded batch."""
import argparse
from contextlib import ExitStack, closing, contextmanager
import errno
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

try:
    import ssl
except ImportError:
    ssl = None

TLS_RETRY = (ssl.SSLWantReadError, ssl.SSLWantWriteError) if ssl else ()

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from crank_lang.interpreter._network_policy import _NetworkPolicy
from crank_lang.ir.ir import lower
from crank_lang.semantics.host_uses import HostUses

if __package__:
    from ._readiness import schedule
    from ._names import _name, endpoint, named_target
    from ._allow_c import native_owners, used_effects
else:  # crank-stream imports run from this directory, independent of any installed tools package.
    from _readiness import schedule
    from _names import _name, endpoint, named_target
    from _allow_c import native_owners, used_effects

CHUNK = 65536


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


@contextmanager
def listen_once(local, policy, timeout):
    local = policy.bind(local)
    family = socket.AF_INET if len(local) == 6 else socket.AF_INET6
    address = socket.inet_ntop(family, local[:-2])
    port = int.from_bytes(local[-2:], 'big')
    with ExitStack() as resources:
        with socket.socket(family, socket.SOCK_STREAM, socket.IPPROTO_TCP) as server:
            # Winsock otherwise permits another process to reuse the grant's port.
            if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
                server.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            if family == socket.AF_INET6:
                server.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            server.bind((address, port))
            listener = policy.listener(local, wire(server, server.getsockname()))
            server.listen(1)
            server.settimeout(timeout)
            accepted, peer = server.accept()
            resources.enter_context(accepted)
        check_tcp(accepted)
        if wire(accepted, accepted.getsockname()) != listener.local:
            raise PermissionError('accepted local endpoint differs')
        listener.accept(wire(accepted, peer))
        listener.accept(wire(accepted, accepted.getpeername()))
        yield accepted


def _pipe_available(fd):
    # CPython on Windows. Peek the private pipe without consuming any bytes.
    import _winapi
    import msvcrt

    handle = msvcrt.get_osfhandle(fd)
    return lambda: _winapi.PeekNamedPipe(handle)[0]


def _request_reader(reader):
    if os.name == 'nt':
        available = _pipe_available(reader.fileno())

        def read(size, budget):
            try:
                count = available()
            except BrokenPipeError:
                return b''
            if not count:
                time.sleep(min(budget, 0.01))
                return None
            # This pipe has a single reader. Leave any payload for the relay.
            return reader.read(min(size, count))
    else:
        poll = select.poll()
        poll.register(reader, select.POLLIN)

        def read(size, budget):
            if poll.poll(math.ceil(1000 * budget)):
                return reader.read(size)
            return None

    return read


class EndpointGrant:
    """One launch, one frame and at most one socket attempt."""

    def __init__(self, peer, local):
        self.peer = endpoint(peer)
        self.local = endpoint(local) if local is not None else b''
        if self.local and len(self.local) != len(self.peer):
            raise ValueError('listener and peer must use the same address family')
        self.used = False

    def frame(self):
        # Compare the complete canonical frame, including family lengths and
        # padding. Only the trusted grant bytes can reach a socket operation.
        def slot(value):
            return bytes([len(value)]) + value.ljust(18, b'\0')

        return bytes([2 if self.local else 1]) + slot(self.peer) + slot(self.local)

    def open(self, resources, child, timeout, idle):
        if self.used:
            raise PermissionError('endpoint grant consumed')
        self.used = True
        start = time.monotonic()
        deadline = start + (timeout if idle is None else min(idle, timeout))

        def remaining():
            budget = deadline - time.monotonic()
            if budget <= 0:
                raise TimeoutError('guest endpoint request timed out')
            return budget

        def finish_failure():
            # Let the guest observe its typed error and run cleanup. A
            # failed setup still makes the launcher fail, even if handled.
            try:
                child.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                pass

        expected = self.frame()
        frame = bytearray()
        read = _request_reader(child.stdout)
        while len(frame) < len(expected):
            chunk = read(len(expected) - len(frame), remaining())
            if chunk is None:
                continue
            if not chunk:
                child.stdin.close()
                finish_failure()
                raise PermissionError('missing or incomplete guest endpoint request')
            frame.extend(chunk)
        remaining()
        # As for --connect, the socket attempt has its own setup budget.
        # Only the synchronous setup wait pauses the guest timers.
        setup = time.monotonic()
        try:
            if frame != expected:
                raise PermissionError('guest endpoint request differs from grant')
            if self.local:
                policy = _NetworkPolicy(local=[self.local], peers=[self.peer])
                attempt = listen_once(self.local, policy, timeout)
            else:
                policy = _NetworkPolicy(outbound=[self.peer])
                attempt = outbound_stream(self.peer, policy, timeout)
            stream = resources.enter_context(attempt)
        except OSError as exc:
            deadline += time.monotonic() - setup
            code = 1 if isinstance(exc, PermissionError) else 2 if isinstance(exc, TimeoutError) else 3
            child.stdin.write(bytes([code]))
            finish_failure()
            raise
        resume = start + (time.monotonic() - setup)
        child.stdin.write(b'\0')
        return stream, resume


def accept_batch_peer(grant, server, scope, active, remaining):
    """Open or reuse the batch listener and verify the accepted peer."""
    policy = _NetworkPolicy(local=[grant.local], peers=[grant.peer])
    local = policy.bind(grant.local)
    if server is None:
        family = socket.AF_INET if len(local) == 6 else socket.AF_INET6
        server = scope.enter_context(socket.socket(family, socket.SOCK_STREAM, socket.IPPROTO_TCP))
        if family == socket.AF_INET6:
            server.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            server.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        server.bind((socket.inet_ntop(family, local[:-2]), int.from_bytes(local[-2:], 'big')))
        policy.listener(local, wire(server, server.getsockname()))
        server.listen(1)
    listener = policy.listener(local, wire(server, server.getsockname()))
    server.settimeout(remaining())
    stream, address = server.accept()
    active.enter_context(stream)
    check_tcp(stream)
    if wire(stream, stream.getsockname()) != listener.local:
        raise PermissionError('accepted local endpoint differs')
    listener.accept(wire(stream, address))
    listener.accept(wire(stream, stream.getpeername()))
    return server, stream


def _expire_batch(child, deadline, cancelled):
    # A Windows timed wait can return before the monotonic deadline.
    # Use the same clock as serve() before terminating a blocked guest.
    while not cancelled.is_set():
        budget = deadline - time.monotonic()
        if budget <= 0:
            child.kill()
            return
        if cancelled.wait(budget):
            return


class EndpointBatch:
    """One bounded guest session, one live TCP stream, a fixed grant order."""

    def __init__(self, peers, local, dial_retries=0):
        if not 0 <= dial_retries <= 7 or (dial_retries and local is not None):
            raise ValueError("expected zero to seven retries for a dial batch only")
        self.dial_retries = dial_retries
        self.grants = tuple(EndpointGrant(peer, local) for peer in peers)
        if not 2 <= len(self.grants) <= 8:
            raise ValueError('expected two to eight batch grants')
        self.used = False

    def _dial(self, grant, active, remaining):
        # Retry only a refused setup. Never catch errors from a transfer.
        for attempt in range(self.dial_retries + 1):
            try:
                return active.enter_context(outbound_stream(
                    grant.peer, _NetworkPolicy(outbound=[grant.peer]), remaining()))
            except ConnectionRefusedError:
                if attempt == self.dial_retries:
                    raise
                time.sleep(min(0.01 * (2 ** attempt), remaining()))

    def serve(self, child, timeout):
        if self.used:
            raise PermissionError('batch grant consumed')
        self.used = True
        deadline = time.monotonic() + timeout

        def remaining():
            budget = deadline - time.monotonic()
            if budget <= 0:
                raise TimeoutError('batch deadline expired')
            return budget

        with ExitStack() as cleanup:
            writable = None
            if os.name == 'nt':
                # Windows poll cannot watch pipe writes. The guest is the
                # only reader and cannot start children. Terminating it at
                # the session deadline releases a full synchronous pipe.
                from threading import Event, Thread
                remaining()
                cancelled = Event()
                expiry = Thread(target=_expire_batch, args=(child, deadline, cancelled))
                expiry.start()
                cleanup.callback(expiry.join)
                cleanup.callback(cancelled.set)
            else:
                writable = select.poll()
                writable.register(child.stdin, select.POLLOUT)
                os.set_blocking(child.stdin.fileno(), False)
            try:
                status = self._serve(child, remaining, writable)
            except OSError:
                # A blocked write can wake with BrokenPipeError on expiry.
                remaining()
                raise
            remaining()
            return status

    def _serve(self, child, remaining, writable):
        read = _request_reader(child.stdout)

        requested = replying = False

        def reply(data):
            nonlocal replying
            replying = True
            view = memoryview(data)
            while view:
                if writable is not None and not writable.poll(math.ceil(1000 * remaining())):
                    continue
                remaining()
                count = child.stdin.write(view)
                if count:
                    view = view[count:]
                elif writable is None:
                    raise BrokenPipeError('no progress writing a batch reply')
            replying = False

        def receive(size):
            frame = bytearray()
            while len(frame) < size:
                chunk = read(size - len(frame), remaining())
                if chunk is None:
                    continue
                if not chunk:
                    raise PermissionError('incomplete batch operation')
                frame.extend(chunk)
            return bytes(frame)

        def run(scope, active):
            nonlocal requested
            server = stream = None
            index = 0
            while True:
                opcode = read(1, remaining())
                if opcode is None:
                    continue
                if not opcode:
                    if not index:
                        raise PermissionError('missing batch request')
                    return
                requested = True
                if opcode in (b'\1', b'\2'):
                    if stream is not None or index >= len(self.grants):
                        raise PermissionError('batch already connected or grants exhausted')
                    grant = self.grants[index]
                    frame = opcode + receive(38)
                    if frame != grant.frame():
                        raise PermissionError('batch request differs from next grant')
                    index += 1
                    remaining()
                    if grant.local:
                        server, stream = accept_batch_peer(grant, server, scope, active, remaining)
                        if index == len(self.grants):
                            server.close()
                    else:
                        stream = self._dial(grant, active, remaining)
                    reply(b'\0')
                    continue
                if opcode == b'\5':
                    if stream is None:
                        raise PermissionError('no active batch connection')
                    active.close()
                    stream = None
                    reply(b'\0\0\0')
                    continue
                if opcode not in (b'\3', b'\4'):
                    raise PermissionError('invalid batch operation')
                size = int.from_bytes(receive(2), 'big')
                if not size:
                    raise PermissionError('empty batch transfer')
                # Drain a complete bounded write before replying, even on refusal.
                # Otherwise the guest may still be blocked filling the command pipe.
                if opcode == b'\4':
                    data = receive(size)
                if stream is None:
                    raise PermissionError('no active batch connection')
                if opcode == b'\3':
                    stream.settimeout(remaining())
                    data = stream.recv(size)
                    reply(b'\0' + len(data).to_bytes(2, 'big') + data)
                else:
                    stream.settimeout(remaining())
                    count = stream.send(data)
                    if not count:
                        raise BrokenPipeError('no TCP write progress')
                    reply(b'\0' + count.to_bytes(2, 'big'))

        try:
            with ExitStack() as scope, ExitStack() as active:
                run(scope, active)
        except OSError as exc:
            # One error terminates the whole batch. Never read or retry another
            # command after an uncertain transfer. Give the guest time to clean up.
            code = 1 if isinstance(exc, PermissionError) else 2 if isinstance(exc, TimeoutError) else 3
            try:
                # No reply is due on initial EOF. Never append a status
                # byte to an incomplete reply either.
                if requested and not replying:
                    remaining()
                    child.stdin.write(bytes([code]))
            except OSError:
                # The guest can close both ends before this best-effort
                # notification (Windows may report EINVAL). Keep the cause.
                pass
            child.stdin.close()
            try:
                child.wait(timeout=min(1, remaining()))
            except (TimeoutError, subprocess.TimeoutExpired):
                pass
            raise
        return child.wait(timeout=remaining())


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


def read_share(available, read, deadline, *, capacity=4096):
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
        if len(record) + count > capacity:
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
    import msvcrt

    msvcrt.setmode(0, os.O_BINARY)
    record = read_share(_pipe_available(0), lambda n: os.read(0, n), deadline)
    return socket.fromshare(record)


@contextmanager
def granted_stream(fd, peer, accept_local, timeout, shared_mode=None, *, parent=None):
    deadline = time.monotonic() + timeout
    if shared_mode is None:
        if parent is not None:
            fd = os.dup(parent.fileno())
        inherited = socket.socket(fileno=fd)
    elif parent is not None:
        # A Winsock socket is not a CRT file descriptor. Duplicate the
        # listener already received from the supervisor, never the handoff.
        inherited = parent.dup()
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
            check_tcp(accepted)
            if wire(accepted, accepted.getsockname()) != listener.local:
                raise PermissionError('accepted local endpoint differs')
            listener.accept(wire(accepted, address))
            listener.accept(wire(accepted, accepted.getpeername()))
            yield accepted


def program(path, target, network=False, scratch=False, clock=False, parallel_io=False, *,
            worker_file_reads=False, allow_c=()):
    _, checker, diagnostics, _ = compile_path(path, target=target)
    if diagnostics:
        raise ValueError(f'{diagnostics[0].code}: {diagnostics[0].message}')
    checker.program_only = True
    checker.include_tests = False
    owners = native_owners(checker) if allow_c else frozenset()
    typed = lower(checker)
    if 'main' not in typed.functions:
        raise ValueError('a main function is required')
    used = used_effects(HostUses(typed), checker, owners, allow_c)
    if network and 'network' not in used:
        raise PermissionError('--network requires a program using core:net')
    if not network and 'network' in used:
        raise PermissionError('core:net requires an explicit --network grant')
    denied = used - {'input', 'output', 'network'}
    if parallel_io:
        denied.discard('threads')
    if clock and network:
        denied.discard('clock')
    if scratch or worker_file_reads:
        denied.discard('files')
    if worker_file_reads:
        denied.discard('anywhere')
    if denied or not allow_c and typed.source_native_only_token is not None:
        raise PermissionError('stream program has forbidden effects: ' +
                              ', '.join(sorted(denied) or ['native-only feature']))
    return typed


def command(path, backend, folder, pipes=None, request=False, scratch=False, clock=False, *,
            parallel_io_threads=None, workers=None, read_files=(), allow_c=()):
    if workers is not None and (backend not in ('wasm', 'direct-wasm') or pipes is None or scratch):
        raise ValueError('Wasm workers require a network grant')
    if read_files and workers is None:
        raise ValueError('--read-file requires --workers')
    if backend == 'interpreter':
        mode = [{1: '--request', 2: '--batch', 3: '--udp'}[request]] if request else []
        if scratch:
            mode.append('--scratch-files')
        if clock:
            mode.append('--clock')
        return [sys.executable, '-I', HERE / 'interpret.py', path, *mode, *map(str, pipes or ())]
    target = 'native' if backend == 'native' else 'wasm'
    typed = program(path, target, pipes is not None, scratch, clock,
                    parallel_io_threads is not None or workers is not None, worker_file_reads=bool(read_files), allow_c=allow_c)
    if workers is not None:
        return worker_command(typed, backend, folder, pipes, workers, read_files, request)
    if backend == 'direct-wasm':
        from crank_lang.backends.direct_wasm.direct_wasm import build
        build(typed, folder, wasm_simd=False)
    else:
        from crank_lang.backends.c.backend import build
        if backend == 'native':
            from crank_lang.backends.c.native_build import host_target
            build(typed, folder, target='native', native_simd=False, parallel_io_threads=parallel_io_threads,
                  _network_pipes=pipes, _network_request=request)
            return [folder / host_target().program_name]
        build(typed, folder, target='wasm')
    argv = ['node', HERE / 'stream.mjs', (ROOT / 'runtime/js/wasm-runtime.mjs').as_uri(), folder]
    if pipes is not None:
        argv.extend(['--network', str(int(request)), *map(str, pipes)])
    if clock:
        argv.append('--clock')
    if scratch:
        argv.append((ROOT / 'runtime/js/wasm-node-files.mjs').as_uri())
    return argv


def worker_command(typed, backend, folder, pipes, workers, read_files, request):
    from crank_lang.backends.shared.wasm_worker_launch import grant_arguments

    mode = {0: 'preconnected', 1: 'request', 2: 'batch', 'slots': 'slots'}[request]
    if backend == 'wasm':
        from crank_lang.backends.c.wasm_tasks import build
        build(typed, folder, workers=workers, file_reads=bool(read_files), cancellation=True, network=mode)
        module = folder
        slots = workers
    elif backend == 'direct-wasm':
        from crank_lang.backends.direct_wasm.wasm_worker_pool import build
        binary, slots = build(typed, workers=workers, io=bool(read_files), network=mode)
        module = folder / 'module.wasm'
        module.write_bytes(binary)
    else:
        raise ValueError('expected a Wasm worker backend')
    grants = grant_arguments(read_files=read_files, read_dirs=(), write_dirs=(),
                             stdin=False, stdout=False, stderr=False)
    return ['node', HERE / 'worker-stream.mjs', backend, module, str(slots), *map(str, pipes), mode, *grants]


class NetworkPipes:
    """The guest gets only two pipe ends, separate from stdio and TCP."""
    def __init__(self, resources, *, overlapped=False):
        if overlapped:
            if __package__:
                from ._iocp import network_handles
            else:
                from _iocp import network_handles
            self.reader, self.into_guest, self.from_guest, self.writer = network_handles(resources)
            self.handles = self.reader.fileno(), self.writer.fileno()
            return

        def pipe():
            source, sink = os.pipe()
            return (resources.enter_context(os.fdopen(source, 'rb', buffering=0)),
                    resources.enter_context(os.fdopen(sink, 'wb', buffering=0)))
        self.reader, self.into_guest = pipe()
        self.from_guest, self.writer = pipe()
        self.handles = self.reader.fileno(), self.writer.fileno()
        if os.name == 'nt':
            import msvcrt
            self.handles = tuple(map(msvcrt.get_osfhandle, self.handles))

    def launch(self, argv, folder):
        options = {}
        with ExitStack() as temporary:
            if os.name == 'nt':
                info = subprocess.STARTUPINFO()
                info.lpAttributeList = {'handle_list': list(self.handles)}
                for handle in self.handles:
                    os.set_handle_inheritable(handle, True)
                    temporary.callback(os.set_handle_inheritable, handle, False)
                options['startupinfo'] = info
            else:
                options['pass_fds'] = self.handles
            child = subprocess.Popen(argv, cwd=folder, stdin=subprocess.DEVNULL,
                                     close_fds=True, **options)
        self.reader.close()
        self.writer.close()
        # The relay treats these two parent-side files as its transfer pair.
        # The child's actual stdout stays local for diagnostics.
        child.stdin, child.stdout = self.into_guest, self.from_guest
        return child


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


def relay(stream, child, timeout, idle_timeout=None, request_bytes=None, *, start=None, cancelled=None):
    """Two independent, bounded queues. Never change the caller's socket mode."""
    task = relay_steps(stream, child, timeout, idle_timeout, request_bytes, start, cancelled)
    with closing(task):
        ready = None
        while True:
            try:
                interests, deadline = task.send(ready)
            except StopIteration as done:
                return done.value
            poll = select.poll()
            for descriptor, mask in interests:
                poll.register(descriptor, mask)
            budget = max(0, deadline - time.monotonic())
            ready = poll.poll(min(1000, math.ceil(budget * 1000)))


def tls_interest(error):
    # A TLS read can require a write, and a write can require a read.
    return select.POLLIN if isinstance(error, ssl.SSLWantReadError) else select.POLLOUT


def relay_steps(stream, child, timeout, idle_timeout, request_bytes, start, cancelled, *, multiplex=False):
    start = time.monotonic() if start is None else start
    end = start + timeout
    idle_end = end if idle_timeout is None else start + idle_timeout

    def timeout_error():
        return TimeoutError('idle stream timed out' if idle_end < end else 'stream session timed out')

    def remaining(progress=False):
        nonlocal idle_end
        if cancelled is not None and cancelled.is_set():
            raise InterruptedError('parallel session cancelled')
        now = time.monotonic()
        if now >= min(end, idle_end):
            raise timeout_error()
        if progress and idle_timeout is not None:
            idle_end = now + idle_timeout
        return min(end, idle_end) - now

    source, sink = child.stdout.fileno(), child.stdin.fileno()
    os.set_blocking(source, False)
    os.set_blocking(sink, False)
    remaining()
    request = RequestBody(stream, request_bytes)
    tls = ssl is not None and isinstance(stream, ssl.SSLSocket)
    read_event, write_event = select.POLLIN, select.POLLOUT
    incoming = outgoing = b''
    while True:
        budget = remaining()
        if child.stdout.closed and not outgoing:
            if multiplex:
                status = child.poll()
                if status is not None:
                    return status
                # Process exit need not coincide with pipe EOF. Never block
                # another guest waiting for this child to terminate.
                yield [], min(end, idle_end, time.monotonic() + 0.01)
                continue
            try:
                status = child.wait(timeout=budget if cancelled is None else min(budget, 0.25))
                if tls and status == 0:
                    stream.settimeout(remaining())
                    stream.unwrap().close()
                return status
            except subprocess.TimeoutExpired:
                if cancelled is not None:
                    continue  # check cancellation and the absolute deadline again
                raise timeout_error() from None
        interests = []
        events = 0
        reading = not child.stdin.closed and not incoming
        if reading:
            events |= read_event
        if outgoing:
            events |= write_event
        if events:
            interests.append((stream.fileno(), events))
        if not child.stdout.closed and not outgoing:
            interests.append((source, select.POLLIN))
        if incoming:
            interests.append((sink, select.POLLOUT))
        # OpenSSL can have decrypted bytes without any kernel readiness.
        if tls and reading and stream.pending():
            ready = [(stream.fileno(), read_event)]
        else:
            ready = yield interests, min(end, idle_end)
        for fd, flags in ready:
            # A ready descriptor can outlive the session's time budget.
            remaining()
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
                    if outgoing and flags & (write_event | select.POLLERR | select.POLLHUP):
                        try:
                            sent = stream.send(outgoing, 0 if tls else socket.MSG_DONTWAIT)
                        except TLS_RETRY as exc:
                            write_event = tls_interest(exc)
                            continue
                        write_event = select.POLLOUT
                        if not sent:
                            raise ConnectionError('no progress writing to peer')
                        remaining(progress=True)
                        request.sent(sent)
                        outgoing = outgoing[sent:]
                    if reading and flags & (read_event | select.POLLERR | select.POLLHUP):
                        remaining()
                        try:
                            incoming = stream.recv(CHUNK, 0 if tls else socket.MSG_DONTWAIT)
                        except TLS_RETRY as exc:
                            read_event = tls_interest(exc)
                            continue
                        read_event = select.POLLIN
                        if not incoming:
                            child.stdin.close()
                        else:
                            remaining(progress=True)
            except BlockingIOError:
                continue


def threaded_relay(stream, child, timeout, idle_timeout=None, request_bytes=None, *, start=None, cancelled=None):
    """Relay one owned connection where socket polling cannot include pipes.

    Each pump holds at most one chunk. Killing the guest releases blocking pipe
    I/O. Short socket waits bound cleanup even when the peer never sends EOF.
    """
    import threading

    start = time.monotonic() if start is None else start
    end = start + timeout
    idle_end = end if idle_timeout is None else start + idle_timeout
    stopped = threading.Event()
    lock = threading.Lock()
    errors = []
    stream.settimeout(0.2)

    def remaining(progress=False):
        nonlocal idle_end
        if cancelled is not None and cancelled.is_set():
            raise InterruptedError('parallel session cancelled')
        with lock:
            now = time.monotonic()
            if now >= min(end, idle_end):
                raise TimeoutError('idle stream timed out' if idle_end < end else 'stream session timed out')
            if progress and idle_timeout is not None:
                idle_end = now + idle_timeout
            return min(end, idle_end) - now

    def receive():
        while not stopped.is_set():
            remaining()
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
        remaining()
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
                remaining()
                try:
                    sent = stream.send(pending)
                except TimeoutError:
                    continue
                if not sent:
                    raise ConnectionError('no progress writing to peer')
                remaining(progress=True)
                request.sent(sent)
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
        # Both pumps can be blocked on guest pipes. The supervising
        # thread must still notice cancellation and kill the guest.
        while True:
            budget = remaining()
            if stopped.wait(budget if cancelled is None else min(budget, 0.2)):
                break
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


def tls_client(ca):
    if ssl is None:
        raise ValueError('TLS requires the Python ssl module')
    # No system roots, SSLKEYLOGFILE, or common-name fallback.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.hostname_checks_common_name = False
    context.load_verify_locations(cafile=ca)
    return context


def run_session(args, path, transfer, session, stream=None, grant=None):
    """Use fresh pipes, build directory and guest process for one launch."""
    if args.connect is not None:
        policy = peer_grant(args.peer)
        destination = policy.connect(endpoint(args.connect))
        context = tls_client(args.tls_ca) if getattr(args, 'tls_ca', None) is not None else None
    request = 2 if isinstance(grant, EndpointBatch) else grant is not None
    prepared = prepare_session(args, path, session, request)
    if args.connect is not None:
        deadline = time.monotonic() + args.timeout
        stream = session.enter_context(outbound_stream(destination, policy, args.timeout))
        if context is not None:
            stream = session.enter_context(context.wrap_socket(
                stream, server_hostname=args.tls_server_name,
                do_handshake_on_connect=False, suppress_ragged_eofs=False))
            budget = deadline - time.monotonic()
            if budget <= 0:
                raise TimeoutError('TLS setup timed out')
            stream.settimeout(budget)
            stream.do_handshake()
            stream.setblocking(False)
    return exchange(args, transfer, session, prepared, stream, grant)


def register_grant(stream, identities):
    """Reject aliases only after validating the connected TCP peer."""
    if sys.platform == 'linux':
        stat = os.fstat(stream.fileno())
        key = stat.st_dev, stat.st_ino
    else:
        # Socket inode numbers need not be unique on Darwin. Include the
        # local endpoint so independent connections to one peer stay valid.
        key = stream.getsockname(), stream.getpeername()
    if key in identities:
        raise ValueError('network grant slots must refer to distinct sockets')
    identities.add(key)


def run_granted_slots(args, path):
    """Launch with validated sockets and optional worker file grants."""
    workers = getattr(args, 'workers', None)
    typed = program(path, 'wasm' if workers else 'native', network=True, clock=args.clock,
                    parallel_io=args.parallel_io or bool(workers), worker_file_reads=bool(workers and args.read_file), allow_c=getattr(args, 'allow_c', ()))
    descriptors = []
    streams = []
    grants = [(args.fd, args.peer)]
    for grant in args.grant_fd:
        raw_fd, separator, peer = grant.partition(',')
        if not separator:
            raise ValueError('use --grant-fd FD,PEER')
        grants.append((int(raw_fd), peer))
    identities = set()
    with ExitStack() as session:
        for fd, peer in grants:
            if not 3 <= fd <= 2147483647 or fd in descriptors:
                raise ValueError('network grant descriptors must be distinct and at least 3')
            stream = session.enter_context(granted_stream(fd, peer, None, args.timeout))
            register_grant(stream, identities)
            streams.append(stream)
            descriptors.append(stream.fileno())
        folder = Path(session.enter_context(guest_directory()))
        if workers:
            from tools.connected_stream._worker_grants import launch
            def command(fds):
                return worker_command(typed, args.backend, folder, [','.join(map(str, fds)), '-'],
                                      workers, args.read_file, 'slots')
            return launch(streams, command, args.timeout)
        from crank_lang.backends.c.backend import build
        from crank_lang.backends.c.native_build import host_target
        build(typed, folder, target='native', _network_grants=tuple(descriptors),
              parallel_io_threads=args.threads if args.parallel_io else None)
        with subprocess.Popen([folder / host_target().program_name], cwd=folder,
                              stdin=subprocess.DEVNULL, pass_fds=tuple(descriptors)) as child:
            try:
                for stream in streams:
                    stream.close()
                status = child.wait(timeout=args.timeout)
            finally:
                if child.poll() is None:
                    child.kill()
        return status if status >= 0 else 128 - status


def restore_windows_grants(streams, blocking):
    # A killed native guest skips its atexit handler. WSAEventSelect is
    # shared across duplicated sockets and prevents returning to blocking
    # mode until explicitly cleared. Try every slot even if one fails.
    import ctypes
    winsock = ctypes.WinDLL('ws2_32')
    select_event = winsock.WSAEventSelect
    select_event.argtypes = [ctypes.c_size_t, ctypes.c_void_p, ctypes.c_long]

    def restore(stream):
        if select_event(stream.fileno(), None, 0):
            raise ctypes.WinError(winsock.WSAGetLastError())
        stream.setblocking(blocking)

    with ExitStack() as cleanup:
        for stream in streams:
            cleanup.callback(restore, stream)


def run_windows_granted_slots(args, path):
    """Validate a bounded handoff before launching either kind of guest."""
    import _winapi
    import msvcrt

    peers = [args.peer, *args.grant_shared]
    msvcrt.setmode(0, os.O_BINARY)
    handoff = read_share(_pipe_available(0), lambda n: os.read(0, n),
                         time.monotonic() + args.timeout, capacity=8 * (4096 + 2))
    workers = getattr(args, 'workers', None)
    typed = program(path, 'wasm' if workers else 'native', network=True, clock=args.clock,
                    parallel_io=args.parallel_io or bool(workers), worker_file_reads=bool(workers and args.read_file), allow_c=getattr(args, 'allow_c', ()))
    with ExitStack() as session:
        streams = []
        identities = set()
        offset = 0
        for peer in peers:
            size = int.from_bytes(handoff[offset:offset + 2], 'little')
            offset += 2
            if not 0 < size <= 4096 or offset + size > len(handoff):
                raise ValueError('invalid multi-socket handoff')
            stream = session.enter_context(socket.fromshare(handoff[offset:offset + size]))
            offset += size
            stream.set_inheritable(False)
            check_peer(stream, peer_grant(peer))
            register_grant(stream, identities)
            streams.append(stream)
        if offset != len(handoff):
            raise ValueError('unexpected multi-socket handoff data')
        folder = Path(session.enter_context(guest_directory()))
        if workers:
            from tools.connected_stream._worker_grants import launch_stdio
            argv = worker_command(typed, args.backend, folder, ['stdio', len(streams)], workers, args.read_file, 'slots')
            return launch_stdio(streams, argv, args.timeout, args.shared_socket == 'blocking')
        # Hold a full bootstrap even if the guest exits without claiming.
        handle, sink = _winapi.CreatePipe(None, 32768)
        session.callback(_winapi.CloseHandle, handle)
        try:
            sink_fd = msvcrt.open_osfhandle(sink, os.O_WRONLY | os.O_BINARY)
        except OSError:
            _winapi.CloseHandle(sink)
            raise
        writer = session.enter_context(os.fdopen(sink_fd, 'wb', buffering=0))
        from crank_lang.backends.c.backend import build
        from crank_lang.backends.c.native_build import host_target
        build(typed, folder, target='native', _windows_network_grants=(handle, len(streams)),
              parallel_io_threads=args.threads if args.parallel_io else None)
        info = subprocess.STARTUPINFO()
        info.lpAttributeList = {'handle_list': [handle]}
        os.set_handle_inheritable(handle, True)
        try:
            child = subprocess.Popen([folder / host_target().program_name], cwd=folder,
                                     stdin=subprocess.DEVNULL, startupinfo=info, close_fds=True)
        finally:
            os.set_handle_inheritable(handle, False)
        with child:
            try:
                for stream in streams:
                    record = stream.share(child.pid)
                    if len(record) > 4096:
                        raise ValueError('oversized guest socket handoff')
                    while record:
                        written = writer.write(record)
                        if not written:
                            raise OSError('socket bootstrap pipe closed')
                        record = record[written:]
                writer.close()
                status = child.wait(timeout=args.timeout)
            finally:
                if child.poll() is None:
                    child.kill()
                child.wait()
                restore_windows_grants(streams, args.shared_socket == 'blocking')
        return status if status >= 0 else 128 - status


@contextmanager
def guest_directory():
    folder = tempfile.TemporaryDirectory(prefix='crank-stream-')
    try:
        yield folder.name
    finally:
        # Windows can briefly retain the executable mapping after the child
        # has been reaped. Retry only directory cleanup, never the session.
        original = sys.exc_info()[1]
        for delay in (0.01, 0.02, 0.04, 0.08, 0.16, 0.32, None):
            try:
                folder.cleanup()
                break
            except OSError as exc:
                if delay is None or getattr(exc, 'winerror', None) not in (5, 32, 33, 145):
                    if original is not None:
                        raise OSError(f'{original} (guest directory cleanup failed: {exc})') from exc
                    raise
                time.sleep(delay)


def prepare_session(args, path, session, request):
    # Reject a missing grant or forbidden effect before initiating
    # an outbound connection or relaying any inherited peer bytes.
    scratch = getattr(args, 'scratch_files', False)
    clock = getattr(args, 'clock', False)
    workers = getattr(args, 'workers', None)
    if args.backend == 'interpreter':
        program(path, 'native', args.network, scratch, clock)
    tmp = session.enter_context(guest_directory())
    # Node on Windows cannot use inherited raw HANDLE values as file descriptors.
    # Give the network adapter exclusive use of the child's two private stdio
    # pipes there. The launcher never connects the guest's ordinary I/O to them.
    pipes = handles = None
    if args.network:
        if os.name == 'nt' and args.backend in ('wasm', 'direct-wasm'):
            handles = (0, 1)
            if clock or workers is not None:
                if __package__:
                    from ._node_pipes import NodeNetworkPipes
                else:
                    from _node_pipes import NodeNetworkPipes
                pipes = NodeNetworkPipes(session, overlapped=args.poll_peers,
                                         readiness=Path(tmp) / 'network-ready' if workers is not None else None)
        else:
            pipes = NetworkPipes(session, overlapped=os.name == 'nt' and args.poll_peers)
            handles = pipes.handles
            if (clock or workers is not None) and os.name == 'posix' and args.backend in ('wasm', 'direct-wasm'):
                # Node must be able to retry a short pipe transfer without
                # entering an unbounded synchronous read or write.
                for fd in handles:
                    os.set_blocking(fd, False)
    options = {'parallel_io_threads': args.threads} if getattr(args, 'parallel_io', False) else {}
    if getattr(args, 'allow_c', ()): options['allow_c'] = args.allow_c
    if workers is not None:
        options.update(workers=workers, read_files=args.read_file)
    argv = command(path, args.backend, Path(tmp), handles, request, scratch, clock, **options)
    # Never make the compiler outputs accessible via the guest directory token.
    cwd = Path.cwd() if workers is not None else tmp
    if scratch:
        cwd = Path(tmp) / 'scratch'
        cwd.mkdir(mode=0o700)
    return argv, cwd, pipes


@contextmanager
def running_guest(prepared, *, popen=None):
    argv, cwd, pipes = prepared
    guest = pipes.launch(argv, cwd) if pipes else (popen or subprocess.Popen)(
        argv, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0, close_fds=True)
    with guest as child:
        try:
            yield child
        finally:
            if child.poll() is None:
                child.kill()


def exchange(args, transfer, session, prepared, stream, grant=None, *, cancelled=None):
    with running_guest(prepared) as child:
        if isinstance(grant, EndpointBatch):
            status = grant.serve(child, args.timeout)
            return status if status >= 0 else 128 - status
        options = {}
        if cancelled is not None:
            options['cancelled'] = cancelled
        if grant is not None:
            stream, options['start'] = grant.open(session, child, args.timeout, args.idle_timeout)
        status = transfer(stream, child, args.timeout, args.idle_timeout, args.request_bytes, **options)
        return status if status >= 0 else 128 - status


def next_stream(args, listener, peer):
    return granted_stream(None, peer, args.accept_local, args.timeout, args.shared_socket, parent=listener)


def polled_guest(args, stream, prepared):
    with stream, running_guest(prepared) as child:
        status = yield from relay_steps(stream, child, args.timeout, args.idle_timeout,
                                        args.request_bytes, None, None, multiplex=True)
        return status if status >= 0 else 128 - status


def serve_parallel(args, path, transfer, listener, peers):
    """Admit the whole ordered list before starting any guest. Join in grant order."""
    from concurrent.futures import ThreadPoolExecutor, wait
    from threading import Event

    cancelled = Event()
    with ExitStack() as batch:
        prepared = [prepare_session(args, path, batch, False) for _ in peers]
        streams = [batch.enter_context(next_stream(args, listener, peer)) for peer in peers]

        if args.poll_peers:
            if os.name == 'nt':
                if __package__:
                    from ._iocp import schedule_windows
                else:
                    from _iocp import schedule_windows
                statuses = schedule_windows(args, streams, prepared, running_guest, RequestBody, CHUNK)
            else:
                statuses = schedule([polled_guest(args, stream, job) for stream, job in zip(streams, prepared)])
            return next((code for code in statuses if code), 0)

        def run_one(stream, job):
            # Close promptly on completion even while another peer is stalled.
            with stream:
                if cancelled.is_set():
                    raise InterruptedError('parallel session cancelled')
                return exchange(args, transfer, batch, job, stream, cancelled=cancelled)

        with ThreadPoolExecutor(max_workers=len(peers)) as pool:
            try:
                jobs = [pool.submit(run_one, stream, job) for stream, job in zip(streams, prepared)]
                # All admitted guests complete, even on a sibling failure.
                wait(jobs)
                return next((code for job in jobs if (code := job.result())), 0)
            except BaseException:
                cancelled.set()
                raise


def serve_workers(args, path, transfer, listener, peers):
    """Bound preparation, admission and execution together. Join in grant order."""
    from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
    from threading import Event

    cancelled = Event()

    def run_one(resources, job, stream):
        with resources:
            if cancelled.is_set():
                raise InterruptedError('peer session cancelled')
            return exchange(args, transfer, resources, job, stream, cancelled=cancelled)

    jobs = []
    active = set()
    with ExitStack() as batch, ThreadPoolExecutor(max_workers=args.peer_workers) as pool:
        try:
            for peer in peers:
                if len(active) == args.peer_workers:
                    _, active = wait(active, return_when=FIRST_COMPLETED)
                # The worker closes the stack before freeing its slot. Keep an
                # idempotent fallback after pool shutdown for interrupted setup
                # or a submit that fails before the worker takes ownership.
                resources = ExitStack()
                batch.callback(resources.close)
                job = prepare_session(args, path, resources, False)
                stream = resources.enter_context(next_stream(args, listener, peer))
                future = pool.submit(run_one, resources, job, stream)
                jobs.append(future)
                active.add(future)
            wait(active)
            return next((code for job in jobs if (code := job.result())), 0)
        except BaseException:
            cancelled.set()
            raise


def serve_peers(args, path, transfer):
    # Validate the entire ordered grant list before the first accept. A later
    # grant never authorizes an earlier connection, even from the same IP.
    peers = [args.peer, *args.next_peer]
    local = endpoint(args.accept_local)
    remotes = [endpoint(peer) for peer in peers]
    if any(len(remote) != len(local) for remote in remotes):
        raise ValueError('listener and peer must use the same address family')
    if len(set(remotes)) != len(peers):
        raise ValueError('each peer may be granted only once')
    source = (socket.socket(fileno=args.fd) if args.shared_socket is None
              else shared_socket(time.monotonic() + args.timeout))
    with source as listener:
        listener.set_inheritable(False)
        if args.shared_socket is not None:
            # fromshare assumes blocking. dup copies the Python timeout
            # setting to the shared socket, so restore it before duplicating.
            listener.setblocking(args.shared_socket == 'blocking')
        if args.peer_workers is not None:
            return serve_workers(args, path, transfer, listener, peers)
        if args.parallel_peers or args.poll_peers:
            return serve_parallel(args, path, transfer, listener, peers)
        for peer in peers:
            # granted_stream owns and closes this duplicate, restoring the
            # shared blocking mode before any guest executes.
            with ExitStack() as session:
                stream = session.enter_context(next_stream(args, listener, peer))
                status = run_session(args, path, transfer, session, stream)
            if status:
                return status
    return 0


def main():
    if __package__:
        from . import _direct, _listen
    else:
        import _direct
        import _listen
    # A mode of its own: the launcher binds and the program accepts (core:listener).
    if _listen.asked(sys.argv[1:]):
        return _listen.main(sys.argv[1:])
    # Another one: the program gets the sockets themselves.
    own, arguments = _listen.own_arguments(sys.argv[1:])
    if _direct.asked(own):
        return _direct.main(own, arguments)
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('source', type=Path)
    parser.add_argument('--tls-ca', metavar='FILE', help='trust only this PEM bundle for outbound TLS (POSIX)')
    parser.add_argument('--tls-server-name', metavar='NAME', type=_name,
                        help='require this DNS identity with --tls-ca')
    parser.add_argument('--name-record', action='append', metavar='NAME=ENDPOINT',
                        help='pin a service to a numeric endpoint (repeatable, no DNS)')
    transport = parser.add_mutually_exclusive_group(required=True)
    transport.add_argument('--fd', type=int, help='inherited TCP descriptor (POSIX only, 3 or higher)')
    transport.add_argument('--shared-socket', choices=('blocking', 'nonblocking'),
                           help='read socket.share bytes from stdin and restore this mode (Windows only)')
    transport.add_argument('--connect-name', metavar='NAME:PORT',
                           help='connect once through an exact --name-record matching --peer')
    transport.add_argument('--connect', help='connect once to this numeric IPv4:port or [IPv6]:port')
    transport.add_argument('--guest-dial', action='store_true',
                           help='allow net.dial once to --peer (requires --network)')
    transport.add_argument('--guest-listen', metavar='LOCAL',
                           help='allow net.accept_once at this endpoint from --peer (requires --network)')
    parser.add_argument('--grant-fd', action='append', metavar='FD,PEER',
                        help='grant another independently connected socket (Linux or macOS native or Wasm workers, up to 7)')
    parser.add_argument('--grant-shared', action='append', metavar='PEER',
                        help='grant another socket in a framed Windows socket.share handoff (up to 7)')
    parser.add_argument('--dial-retries', type=int, default=0, choices=range(8),
                        help='extra attempts per refused guest dial in an ordered batch')
    parser.add_argument('--also-peer', action='append', metavar='PEER',
                        help='authorize another exact peer in this guest batch (up to 7 times)')
    parser.add_argument('--scratch-files', action='store_true',
                        help='grant a fresh temporary working directory per session (Linux or native Windows)')
    parser.add_argument('--clock', action='store_true',
                        help='grant guest clock access for network deadlines (requires --network)')
    parser.add_argument('--network', action='store_true',
                        help='grant core:net a dedicated connection instead of relaying stdio')
    parser.add_argument('--peer', required=True, help='exact IPv4:port or [IPv6]:port')
    parser.add_argument('--accept-local', help='accept on a listener bound to this exact IP:port')
    scheduling = parser.add_mutually_exclusive_group()
    scheduling.add_argument('--peer-workers', type=int, metavar='N',
                            help='run 1 to 8 sessions as peers arrive (inherited listener, up to 32 grants)')
    scheduling.add_argument('--poll-peers', action='store_true',
                            help='multiplex admitted guests on one POSIX poll or Windows IOCP loop (2 to 8 grants)')
    scheduling.add_argument('--parallel-peers', action='store_true',
                            help='admit the whole ordered listener grant list and run one guest per peer concurrently')
    parser.add_argument('--next-peer', action='append', metavar='PEER',
                        help='accept one more exact peer in order (7 additional grants, or 31 with --peer-workers)')
    parser.add_argument('--backend', choices=['interpreter', 'native', 'wasm', 'direct-wasm'], default='interpreter')
    parser.add_argument('--allow-c', action='append', default=[], metavar='NAME',
                        help='let this library of the guest use C and unsafe code, which no other grant then limits (native only, repeatable)')
    parser.add_argument('--parallel-io', action='store_true', help='schedule independent native guest I/O')
    parser.add_argument('--threads', type=int, help='native guest caller and worker thread budget')
    parser.add_argument('--workers', type=int, metavar='N', help='Node Wasm workers for a TCP grant (1 to 8)')
    parser.add_argument('--read-file', action='append', default=[], metavar='PATH',
                        help='allow a regular file to be opened for reading by a Node Wasm worker guest')
    parser.add_argument('--timeout', type=float, default=30, help='time limit in seconds for connection setup and again for the guest')
    parser.add_argument('--request-bytes', type=int, metavar='N',
                        help='send exactly N guest bytes, then half-close TCP output and keep receiving')
    parser.add_argument('--idle-timeout', type=float,
                        help='maximum seconds without TCP byte transfer during the guest session')
    args = parser.parse_args()
    if args.allow_c and args.backend != 'native':
        parser.error('--allow-c requires --backend native')
    if args.grant_fd:
        if (len(args.grant_fd) > 7 or sys.platform not in ('linux', 'darwin')
                or (args.backend != 'native' and not args.workers)
                or not args.network or args.fd is None or args.accept_local is not None
                or args.request_bytes is not None or args.idle_timeout is not None
                or args.scratch_files or args.next_peer or args.also_peer):
            parser.error('--grant-fd requires Linux or macOS native or Wasm workers with --network and distinct inherited TCP sockets')
    if args.grant_shared:
        if (len(args.grant_shared) > 7 or os.name != 'nt'
                or (args.backend != 'native' and not args.workers)
                or not args.network or args.shared_socket is None or args.accept_local is not None
                or args.request_bytes is not None or args.idle_timeout is not None
                or args.scratch_files or args.next_peer or args.also_peer):
            parser.error('--grant-shared requires Windows native or Wasm workers with --network and distinct shared TCP sockets')
    if args.parallel_io:
        if args.backend != 'native' or not args.network or sys.platform not in ('linux', 'darwin', 'win32'):
            parser.error('--parallel-io requires --backend native and --network on Linux, macOS or Windows')
        if args.threads is None or not 2 <= args.threads <= 2147483647:
            parser.error('--parallel-io requires --threads N with 2 <= N <= 2147483647')
    elif args.threads is not None:
        parser.error('--threads requires --parallel-io')
    if args.connect_name is not None:
        if not args.name_record:
            parser.error('--connect-name requires --name-record')
        try:
            args.connect = named_target(args.connect_name, args.name_record, args.peer)
        except (ValueError, PermissionError) as exc:
            parser.error(str(exc))
    elif args.name_record:
        parser.error('--name-record requires --connect-name')
    if args.tls_ca is not None or args.tls_server_name is not None:
        if not args.tls_ca or not args.tls_server_name:
            parser.error('TLS requires both --tls-ca and --tls-server-name')
        if os.name != 'posix' or args.connect is None or args.request_bytes is not None:
            parser.error('TLS requires POSIX --connect or --connect-name without --request-bytes')
        if args.connect_name and args.connect_name.split(':')[0].lower() != args.tls_server_name:
            parser.error('--tls-server-name must match --connect-name')
    if args.clock and not args.network:
        parser.error('--clock requires --network')
    if args.scratch_files:
        linux_scratch = sys.platform == 'linux' and Path('/proc/self/fd').is_dir()
        windows_scratch = sys.platform == 'win32' and args.backend == 'native'
        if not (linux_scratch or windows_scratch):
            parser.error('--scratch-files requires Linux with /proc/self/fd or the Windows native backend')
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
    request = args.guest_dial or args.guest_listen is not None
    if args.workers is not None:
        if not (args.network and not args.scratch_files and args.backend in ('wasm', 'direct-wasm')):
            parser.error('--workers requires an explicit --network grant and a Wasm backend without --scratch-files')
        if not 1 <= args.workers <= 8:
            parser.error('--workers must be between 1 and 8')
        if len(args.read_file) > 32:
            parser.error('expected at most 32 --read-file grants')
    elif args.read_file:
        parser.error('--read-file requires --workers')
    if request and not args.network:
        parser.error('guest endpoint requests require --network')
    if args.accept_local is not None and (request or args.connect is not None):
        parser.error('--accept-local requires --fd or --shared-socket')
    if args.peer_workers is not None:
        if not 1 <= args.peer_workers <= 8:
            parser.error('--peer-workers requires 1 to 8 workers')
        if not args.next_peer:
            parser.error('--peer-workers requires --next-peer')
    if args.poll_peers and not args.next_peer:
        parser.error('--poll-peers requires --next-peer')
    if args.poll_peers and os.name == 'nt' and sys.version_info < (3, 11):
        parser.error('--poll-peers requires Python 3.11 or newer on Windows')
    if args.parallel_peers and not args.next_peer:
        parser.error('--parallel-peers requires --next-peer')
    if args.next_peer:
        if args.accept_local is None or (args.fd is None and args.shared_socket is None):
            parser.error('--next-peer requires --accept-local and --fd or --shared-socket')
        limit = 31 if args.peer_workers is not None else 7
        if len(args.next_peer) > limit:
            parser.error(f'at most {limit} --next-peer grants are allowed')
    # POSIX descriptors are signed C ints. Reject overflow before socket()
    # can truncate a large argument to a different inherited descriptor.
    if args.fd is not None and not 3 <= args.fd <= 2147483647:
        parser.error('use an fd between 3 and 2147483647')
    if args.request_bytes is not None and not 0 <= args.request_bytes < 1 << 64:
        parser.error('use a request size between 0 and 18446744073709551615 bytes')
    if args.dial_retries and not (args.guest_dial and args.also_peer):
        parser.error('--dial-retries requires --guest-dial and --also-peer')
    if args.also_peer:
        if not request:
            parser.error('--also-peer requires --guest-dial or --guest-listen')
        if args.request_bytes is not None or args.idle_timeout is not None:
            parser.error('batch requests use --timeout only')
    if not 0 < args.timeout <= 86400:
        parser.error('use a timeout in (0, 86400]')
    if args.idle_timeout is not None and not 0 < args.idle_timeout <= 86400:
        parser.error('use an idle timeout in (0, 86400]')
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        path = args.source.resolve()
        if args.grant_fd:
            return run_granted_slots(args, path)
        if args.grant_shared:
            return run_windows_granted_slots(args, path)
        if args.next_peer:
            return serve_peers(args, path, transfer)
        with ExitStack() as session:
            stream = grant = None
            if args.also_peer:
                grant = EndpointBatch([args.peer, *args.also_peer], args.guest_listen, args.dial_retries)
            elif request:
                grant = EndpointGrant(args.peer, args.guest_listen)
            elif args.connect is None:
                stream = session.enter_context(granted_stream(args.fd, args.peer, args.accept_local,
                                                              args.timeout, args.shared_socket))
            return run_session(args, path, transfer, session, stream, grant)
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode(errors='replace') if isinstance(exc.stderr, bytes) else exc.stderr
        parser.exit(1, f'connected stream: {detail or exc}\n')
    except (OSError, ValueError, subprocess.SubprocessError, Fault) as exc:
        parser.exit(1, f'connected stream: {exc}\n')


if __name__ == '__main__':
    sys.exit(main())
