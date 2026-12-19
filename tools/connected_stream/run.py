"""Run a Crank stream program over one explicitly granted, connected POSIX TCP descriptor."""
import argparse
import ipaddress
import math
import os
from pathlib import Path
import select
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


def peer_grant(text):
    host, sep, port = text.rpartition(':')
    if (not sep or not port.isascii() or not port.isdecimal() or port.startswith('0')
            or len(port) > 5 or int(port) > 65535):
        raise ValueError('expected a numeric peer with a port from 1 to 65535')
    if '%' in host:
        raise ValueError('scoped peers are unsupported')
    if host.startswith('[') and host.endswith(']'):
        address = ipaddress.IPv6Address(host[1:-1])
        if address.ipv4_mapped is not None:
            raise ValueError('mapped IPv6 peers require separate IPv4 authority')
    else:
        address = ipaddress.IPv4Address(host)
    wire = address.packed + int(port).to_bytes(2, 'big')
    return _NetworkPolicy(outbound=[wire])


def check_peer(stream, policy):
    if (stream.family not in (socket.AF_INET, socket.AF_INET6)
            or stream.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_STREAM):
        raise ValueError('expected a connected Internet TCP socket')
    # Also refuse non-TCP stream protocols on hosts with protocol introspection.
    if (hasattr(socket, 'SO_PROTOCOL')
            and stream.getsockopt(socket.SOL_SOCKET, socket.SO_PROTOCOL) != socket.IPPROTO_TCP):
        raise ValueError('expected TCP')
    stream.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY)
    host, port, *extra = stream.getpeername()
    if extra and extra != [0, 0]:
        raise PermissionError('scoped or flow-labelled peer')
    policy.connect(socket.inet_pton(stream.family, host) + port.to_bytes(2, 'big'))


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


def relay(stream, child, timeout):
    """Two independent, bounded queues. Never change the caller's socket mode."""
    end = time.monotonic() + timeout
    source, sink = child.stdout.fileno(), child.stdin.fileno()
    os.set_blocking(source, False)
    os.set_blocking(sink, False)
    incoming = outgoing = b''
    while True:
        remaining = end - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('stream session timed out')
        if child.stdout.closed and not outgoing:
            return child.wait(timeout=remaining)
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
        for fd, flags in poll.poll(min(1000, math.ceil(remaining * 1000))):
            try:
                if fd == source:
                    outgoing = os.read(source, CHUNK)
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
                        outgoing = outgoing[sent:]
                    if events & select.POLLIN and flags & (select.POLLIN | select.POLLERR | select.POLLHUP):
                        incoming = stream.recv(CHUNK, socket.MSG_DONTWAIT)
                        if not incoming:
                            child.stdin.close()
            except BlockingIOError:
                continue


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('--fd', type=int, required=True, help='inherited connected TCP descriptor (3 or higher)')
    parser.add_argument('--peer', required=True, help='exact IPv4:port or [IPv6]:port')
    parser.add_argument('--backend', choices=['interpreter', 'native', 'wasm', 'direct-wasm'], default='interpreter')
    parser.add_argument('--timeout', type=float, default=30, help='session time limit in seconds')
    args = parser.parse_args()
    if os.name != 'posix' or not hasattr(select, 'poll') or not hasattr(socket, 'MSG_DONTWAIT'):
        parser.error('requires POSIX descriptor passing and poll')
    if args.fd < 3 or not 0 < args.timeout <= 86400:
        parser.error('use an fd >= 3 and timeout in (0, 86400]')
    try:
        policy = peer_grant(args.peer)
        # Take ownership of the inherited copy before spawning any tools.
        with socket.socket(fileno=args.fd) as stream:
            stream.set_inheritable(False)
            check_peer(stream, policy)
            with tempfile.TemporaryDirectory(prefix='crank-stream-') as tmp:
                argv = command(args.source.resolve(), args.backend, Path(tmp))
                with subprocess.Popen(argv, cwd=tmp, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      bufsize=0, close_fds=True) as child:
                    try:
                        return relay(stream, child, args.timeout)
                    finally:
                        if child.poll() is None:
                            child.kill()
    except (OSError, ValueError, subprocess.SubprocessError, Fault) as exc:
        parser.exit(1, f'connected stream: {exc}\n')


if __name__ == '__main__':
    sys.exit(main())
