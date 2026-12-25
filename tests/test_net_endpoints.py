"""One checked guest request per launch. Every real socket is loopback."""
from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
from itertools import product
from pathlib import Path
import io
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, call, patch

from crank_lang.frontend.frontend import Fault
from crank_lang.interpreter.runtime import Interpreter
from tools.checks.conformance import checked
from tools.connected_stream import run


def guest(path, peer, local=None):
    lines = [f'let peer = net_address.parse_endpoint("{peer}") catch return 21']
    if local is None:
        call = 'net.dial(move system, peer)'
    else:
        lines.append(f'let local = net_address.parse_endpoint("{local}") catch return 22')
        call = 'net.accept_once(move system, local, peer)'
    path.write_text('''import "core:host"
import "core:net"
import "core:net_address"

fn main(system: host.Host) -> i32 {
''' + '\n'.join('    ' + line for line in lines) + '''
    mut conn = ''' + call + ''' catch |why| {
        if why == net.Error.ConnectionNotGranted { return 31 }
        if why == net.Error.TimedOut { return 32 }
        if why == net.Error.ConnectionOpenFailed { return 33 }
        return 34
    }
    defer net.discard(move conn)
    mut bytes = [4]u8 { repeat 0 }
    mut count: usize = 0
    net.read_exact(mut conn, mut bytes, mut count) catch return 41
    net.write_all(mut conn, view(bytes), mut count) catch return 42
    return 0
}
''')


def bound(resources, host='127.0.0.1'):
    family = socket.AF_INET6 if ':' in host else socket.AF_INET
    sock = resources.enter_context(socket.socket(family))
    sock.bind((host, 0))
    sock.settimeout(60)
    name = f'[{host}]' if family == socket.AF_INET6 else host
    return sock, f'{name}:{sock.getsockname()[1]}'


def exchange(peer):
    peer.settimeout(60)
    peer.sendall(b'\x00\xff\r\n')
    peer.shutdown(socket.SHUT_WR)
    with peer.makefile('rb') as reply:
        return reply.read()


DUPLEX_GUEST = """import "core:host"
import "core:net"

fn main(system: host.Host) -> i32 {
    let conn = net.take(move system) catch return 1
    let halves = net.split(move conn)
    let net.Duplex { reader: input, writer: output } = move halves
    mut reader = move input
    mut writer = move output
    mut data = [1]u8 { 0 }
    let count = net.read_half(mut reader, mut data) catch 0
    let sent = net.write_half(mut writer, view(data)) catch 0
    mut whole = net.reunite(move reader, move writer)
    defer net.discard(move whole)
    let eof = net.read(mut whole, mut data) catch return 3
    if count == 1 and sent == 1 and eof == 0 { return 0 }
    return 2
}
"""


class DuplexTests(unittest.TestCase):
    def test_halves_transfer_then_reunite_on_every_backend(self):
        with ExitStack() as resources:
            folder = resources.enter_context(tempfile.TemporaryDirectory())
            path = Path(folder) / 'duplex.crk'
            path.write_text(DUPLEX_GUEST)
            server, endpoint = bound(resources)
            server.listen(1)
            for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
                with self.subTest(backend=backend):
                    command = [sys.executable, run.ROOT / 'crank-stream', path, '--backend', backend,
                               '--network', '--connect', endpoint, '--peer', endpoint]
                    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as guest:
                        try:
                            with server.accept()[0] as remote:
                                remote.settimeout(60)
                                remote.sendall(b'x')
                                remote.shutdown(socket.SHUT_WR)
                                self.assertEqual(remote.recv(1), b'x')
                            _, error = guest.communicate(timeout=60)
                            self.assertEqual(guest.returncode, 0, error)
                        finally:
                            if guest.poll() is None:
                                guest.kill()

    def test_split_connection_and_halves_cannot_be_reused_or_forged(self):
        before = DUPLEX_GUEST[:DUPLEX_GUEST.index('    let count')]
        before = before.replace('-> i32', '-> net.TransferError!i32')
        cases = [
            ('    net.discard(move conn)\n    return 0\n}', 'E160'),
            ('    let forged = net.Reader { access: 0 }\n    return 0\n}', 'E206'),
            ('    return 0\n}', 'E331'),
            ('    let whole = net.reunite(move reader, move writer)\n'
             '    net.discard(move whole)\n'
             '    let count = net.read_half(mut reader, mut data) catch 0\n'
             '    return 0\n}', 'E160'),
            ('    try task_scope group = task.scope(task.sequential(), task.Policy.join_all) {\n'
             '        let reading = try spawn group, net.read_half(mut reader, mut data)\n'
             '        let whole = net.reunite(move reader, move writer)\n'
             '        net.discard(move whole)\n'
             '    }\n'
             '    return 0\n}', 'E172'),
        ]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'duplex.crk'
            for ending, code in cases:
                with self.subTest(code=code):
                    path.write_text(before + ending)
                    with self.assertRaises(Fault) as caught:
                        checked(path)
                    self.assertEqual(caught.exception.diagnostic.code, code)


class GuestClaimTests(unittest.TestCase):
    def test_denial_and_short_control_writes_close_once(self):
        peer = '[::1]:65535'
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'main.crk'
            guest(path, peer)
            program = checked(path)
        for request, status, result in [(False, None, 31), (True, 1, 31), (True, 2, 32),
                                        (True, 3, 33), (True, 255, 33), (True, None, 34)]:
            with self.subTest(request=request, status=status):
                reader, writer = Mock(), Mock()
                out = bytearray()

                def write(data):
                    out.extend(data[:3])
                    return min(3, len(data))

                writer.write.side_effect = write
                reader.read.return_value = b'' if status is None else bytes([status])
                vm = Interpreter(program, self.fail)
                vm.network_grant = reader, writer
                vm.network_request = request
                self.assertEqual(vm.run(), result)
                self.assertEqual(out, b'\x01\x12' + run.endpoint(peer) + bytes(19) if request else b'')
                reader.close.assert_called_once_with()
                writer.close.assert_called_once_with()
                self.assertIsNone(vm.network_connection)
                self.assertIsNone(vm.network_grant)


class WindowsRequestTests(unittest.TestCase):
    def test_fragmented_header_leaves_payload_and_excludes_only_socket_setup(self):
        peer = '127.0.0.1:8080'
        frame = b'\x01\x06' + run.endpoint(peer) + bytes(31)
        child = Mock()
        child.stdout.read.side_effect = io.BytesIO(frame + b'payload').read
        available = Mock(side_effect=[0, 3, 43])
        clock = 0

        def advance(delay):
            nonlocal clock
            clock += delay

        def setup(*args):
            advance(5)
            return ExitStack()

        with ExitStack() as session, patch.object(run, 'os') as platform, \
                patch.object(run, '_pipe_available', return_value=available), \
                patch.object(run, 'outbound_stream', side_effect=setup), \
                patch.object(run, 'time') as timer:
            platform.name = 'nt'
            timer.monotonic.side_effect = lambda: clock
            timer.sleep.side_effect = advance
            _, start = run.EndpointGrant(peer, None).open(session, child, 20, 2)
            self.assertAlmostEqual(clock - start, .01)
            self.assertEqual(child.stdout.read(), b'payload')
            child.stdin.write.assert_called_once_with(b'\0')

    def test_closed_pipe_denies_once_before_socket(self):
        with ExitStack() as session, patch.object(run, 'os') as platform, \
                patch.object(run, '_pipe_available', return_value=Mock(side_effect=[1, BrokenPipeError])), \
                patch.object(socket, 'socket') as create:
            platform.name = 'nt'
            child = Mock()
            child.stdout.read.return_value = b'\x01'
            grant = run.EndpointGrant('127.0.0.1:80', None)
            with self.assertRaisesRegex(PermissionError, 'incomplete'):
                grant.open(session, child, 2, None)
            with self.assertRaisesRegex(PermissionError, 'consumed'):
                grant.open(session, child, 2, None)
            create.assert_not_called()
            child.stdin.close.assert_called_once_with()

    def test_threaded_transfer_inherits_request_deadlines(self):
        for timeout, idle, reason in [(10, 1, 'idle stream'), (1, None, 'stream session')]:
            stream, child = Mock(), Mock()
            child.poll.return_value = None
            child.stdout.read.return_value = b''
            stream.recv.return_value = b''
            with patch.object(run, 'time', Mock(monotonic=lambda: 2)):
                with self.assertRaisesRegex(TimeoutError, reason):
                    run.threaded_relay(stream, child, timeout, idle, start=0)
            child.stdout.read.assert_not_called()
            stream.recv.assert_not_called()
            child.kill.assert_called_once_with()

    def test_windows_launch_failure_restores_inheritance_and_releases_pipes(self):
        for partial in (True, False):
            with self.subTest(partial=partial), ExitStack() as session:
                pipes = run.NetworkPipes(session)
                reader, writer = pipes.handles
                with patch.object(run, 'os') as platform, patch.object(run, 'subprocess') as processes:
                    platform.name = 'nt'
                    toggle = platform.set_handle_inheritable
                    if partial:
                        toggle.side_effect = [None, OSError('set failed'), None]
                    processes.Popen.side_effect = OSError('launch failed')
                    with self.assertRaises(OSError):
                        pipes.launch(['guest'], '.')
                    expected = [call(reader, True), call(writer, True)]
                    if partial:
                        processes.Popen.assert_not_called()
                    else:
                        expected.append(call(writer, False))
                        options = processes.Popen.call_args.kwargs
                        self.assertTrue(options['close_fds'])
                        self.assertEqual(options['startupinfo'].lpAttributeList,
                                         {'handle_list': [reader, writer]})
                    self.assertEqual(toggle.call_args_list, [*expected, call(reader, False)])
            for pipe in (pipes.reader, pipes.writer, pipes.into_guest, pipes.from_guest):
                self.assertTrue(pipe.closed)

    def test_windows_listener_refuses_if_exclusive_bind_cannot_be_set(self):
        local = run.endpoint('127.0.0.1:8080')
        policy = run._NetworkPolicy(local=[local], peers=[run.endpoint('127.0.0.1:8081')])
        with patch.object(socket, 'SO_EXCLUSIVEADDRUSE', 42, create=True), patch.object(socket, 'socket') as create:
            server = create.return_value.__enter__.return_value
            server.setsockopt.side_effect = OSError('exclusive bind unavailable')
            with self.assertRaisesRegex(OSError, 'exclusive bind unavailable'), run.listen_once(local, policy, 1):
                self.fail('unexpected accept')
            server.setsockopt.assert_called_once_with(socket.SOL_SOCKET, 42, 1)
            server.bind.assert_not_called()
            create.return_value.__exit__.assert_called_once()

    def test_windows_public_requests_require_explicit_network_grant(self):
        peer = '127.0.0.1:8080'
        for local in (None, '127.0.0.1:9000'):
            mode = ['--guest-listen', local] if local else ['--guest-dial']
            argv = ['crank-stream', 'missing.crk', '--peer', peer, *mode]
            with patch.object(sys, 'argv', argv), patch.object(run, 'os') as platform, \
                    patch.object(run.signal, 'signal'), patch.object(run, 'run_session', return_value=0) as session:
                platform.name = 'nt'
                with patch.object(sys, 'stderr', io.StringIO()) as err, self.assertRaises(SystemExit) as failure:
                    run.main()
                self.assertEqual(failure.exception.code, 2)
                self.assertIn('require --network', err.getvalue())
                session.assert_not_called()
                argv.append('--network')
                self.assertEqual(run.main(), 0)
                session.assert_called_once()
                _, _, transfer, _, stream, grant = session.call_args.args
                self.assertIs(transfer, run.threaded_relay)
                self.assertIsNone(stream)
                self.assertFalse(grant.used)
                self.assertEqual(grant.frame(), run.EndpointGrant(peer, local).frame())


@unittest.skipUnless(os.name == 'nt' or (os.name == 'posix' and hasattr(run.select, 'poll')),
                     'guest endpoint launcher')
class EndpointTests(unittest.TestCase):
    def setUp(self):
        self.resources = ExitStack()
        self.addCleanup(self.resources.close)
        self.path = Path(self.resources.enter_context(tempfile.TemporaryDirectory())) / 'main.crk'

    def test_wrong_direction_family_port_padding_and_truncation_consumed_before_socket(self):
        peer = '127.0.0.1:8080'
        frame = b'\x01\x06' + run.endpoint(peer) + bytes(31)
        with patch.object(socket, 'socket') as create, patch.object(socket, 'getaddrinfo') as lookup:
            for index in (0, 1, 2, 7, 8, 20, 38, None):
                request = bytearray(frame)
                if index is None:
                    request.pop()
                else:
                    request[index] ^= 1
                source, sink = os.pipe()
                with os.fdopen(source, 'rb', buffering=0) as reader:
                    with os.fdopen(sink, 'wb') as writer:
                        writer.write(request)
                    child = Mock(stdout=reader)
                    grant = run.EndpointGrant(peer, None)
                    with self.assertRaises(PermissionError):
                        grant.open(self.resources, child, 2, None)
                    with self.assertRaisesRegex(PermissionError, 'consumed'):
                        grant.open(self.resources, child, 2, None)
            create.assert_not_called()
            lookup.assert_not_called()

    def test_stalled_frame_uses_idle_deadline(self):
        source, sink = os.pipe()
        with os.fdopen(source, 'rb', buffering=0) as reader, os.fdopen(sink, 'wb') as writer:
            writer.write(b'\x01')
            writer.flush()
            with patch.object(socket, 'socket') as create, self.assertRaises(TimeoutError):
                run.EndpointGrant('127.0.0.1:80', None).open(self.resources, Mock(stdout=reader), 30, .02)
            create.assert_not_called()

    def test_setup_errors_reach_guest_and_cannot_retry(self):
        peer = '127.0.0.1:8080'
        frame = b'\x01\x06' + run.endpoint(peer) + bytes(31)
        for error, code in ((PermissionError, 1), (TimeoutError, 2), (ConnectionRefusedError, 3)):
            source, sink = os.pipe()
            with os.fdopen(source, 'rb', buffering=0) as reader, os.fdopen(sink, 'wb') as writer:
                writer.write(frame)
                writer.flush()
                child = Mock(stdout=reader)
                grant = run.EndpointGrant(peer, None)
                with patch.object(socket.socket, 'connect', side_effect=error) as connect:
                    with self.assertRaises(error):
                        grant.open(self.resources, child, 2, None)
                    with self.assertRaisesRegex(PermissionError, 'consumed'):
                        grant.open(self.resources, child, 2, None)
                    connect.assert_called_once_with(('127.0.0.1', 8080))
                child.stdin.write.assert_called_once_with(bytes([code]))
                child.wait.assert_called_once()

    def test_wrong_first_peer_is_closed_and_listener_released(self):
        reserve, local = bound(self.resources)
        _, allowed = bound(self.resources)
        other, _ = bound(self.resources)
        address = reserve.getsockname()
        reserve.close()
        listen = socket.socket.listen

        listeners = []

        def start(server, backlog):
            listeners.append(server)
            listen(server, backlog)
            other.connect(address)

        wire = run.endpoint(local)
        policy = run._NetworkPolicy(local=[wire], peers=[run.endpoint(allowed)])
        with patch.object(socket.socket, 'listen', start), self.assertRaises(PermissionError):
            with run.listen_once(wire, policy, 2):
                self.fail('unexpected peer')
        self.assertEqual([server.fileno() for server in listeners], [-1])
        self.assertEqual(other.recv(1), b'')
        with socket.socket() as next_client, self.assertRaises(ConnectionRefusedError):
            # Winsock can retry a refused loopback connect for more than two seconds.
            # Require the actual refusal, never a timeout, even on a busy runner.
            next_client.settimeout(60 if os.name == 'nt' else 2)
            next_client.connect(address)

    def test_dial_and_accept_on_both_hosts(self):
        # Start the client only after listen succeeds. No retries, sleeps or DNS.
        for backend, incoming, host in product(('interpreter', 'native'), (False, True), ('127.0.0.1', '::1')):
            with self.subTest(backend=backend, incoming=incoming, host=host), ExitStack() as resources:
                pool = resources.enter_context(ThreadPoolExecutor(max_workers=1))
                remote, peer = bound(resources, host)
                argv = ['crank-stream', str(self.path), '--network', '--backend', backend, '--peer', peer]
                if incoming:
                    reserve, local = bound(resources, host)
                    guest(self.path, peer, local)
                    argv.extend(['--guest-listen', local])
                    address = reserve.getsockname()
                    bind = socket.socket.bind

                    def release_and_bind(server, target):
                        reserve.close()
                        bind(server, target)

                    resources.enter_context(patch.object(socket.socket, 'bind', release_and_bind))
                    listen = socket.socket.listen

                    def start(server, backlog):
                        nonlocal reply
                        listen(server, backlog)
                        remote.connect(address)
                        reply = pool.submit(exchange, remote)

                    resources.enter_context(patch.object(socket.socket, 'listen', start))
                else:
                    guest(self.path, peer)
                    argv.append('--guest-dial')
                    remote.listen(1)

                    def respond():
                        with remote.accept()[0] as client:
                            return exchange(client)

                    reply = pool.submit(respond)
                with patch.object(sys, 'argv', argv), patch.object(run.signal, 'signal'), \
                        patch.object(socket, 'getaddrinfo', side_effect=AssertionError):
                    self.assertEqual(run.main(), 0)
                self.assertEqual(reply.result(timeout=60), b'\x00\xff\r\n')

    def test_rejected_programs_and_wrong_claims_leave_listener_empty(self):
        server, peer = bound(self.resources)
        server.listen(1)
        server.setblocking(False)
        _, other = bound(self.resources)
        for backend in ('interpreter', 'native'):
            for case in ('endpoint', 'direction', 'take', 'clock'):
                with self.subTest(case=case, backend=backend):
                    guest(self.path, other if case == 'endpoint' else peer,
                          other if case == 'direction' else None)
                    source = self.path
                    if case == 'clock':
                        source.write_text(source.read_text().replace('    let peer =',
                            '    let clock = time.monotonic(system)\n    let instant = time.now(clock)\n    let peer ='))
                        message = b'forbidden effects: clock'
                    elif case == 'take':
                        source = run.ROOT / 'tests/fixtures/stream-net.crk'
                        message = b'missing or incomplete guest endpoint request'
                    else:
                        message = b'differs from grant'
                    launcher = [sys.executable, run.ROOT / 'crank-stream']
                    result = subprocess.run([*launcher, source, '--backend', backend, '--network',
                                             '--guest-dial', '--peer', peer],
                                            cwd=run.ROOT, capture_output=True, timeout=60)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn(message, result.stderr)
                    with self.assertRaises(BlockingIOError):
                        server.accept()

    def test_no_grant_and_preconnected_grant_do_not_transmit_request(self):
        server, peer = bound(self.resources)
        server.listen(1)
        guest(self.path, peer)
        for backend in ('interpreter', 'native'):
            result = subprocess.run([sys.executable, run.ROOT / 'crank', 'run', '--backend', backend, self.path],
                                    capture_output=True, timeout=60)
            self.assertEqual(result.returncode, 31, result.stderr)
            with subprocess.Popen([sys.executable, run.ROOT / 'crank-stream', self.path, '--backend', backend,
                                   '--network', '--connect', peer, '--peer', peer],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as host:
                with server.accept()[0] as remote:
                    remote.settimeout(60)
                    self.assertEqual(remote.recv(1), b'')
                _, err = host.communicate(timeout=60)
                self.assertEqual(host.returncode, 31, err)
