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
from unittest.mock import Mock, patch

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
        if why == net.Error.NotGranted { return 31 }
        if why == net.Error.TimedOut { return 32 }
        if why == net.Error.OpenFailed { return 33 }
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
    sock.settimeout(15)
    name = f'[{host}]' if family == socket.AF_INET6 else host
    return sock, f'{name}:{sock.getsockname()[1]}'


def exchange(peer):
    peer.settimeout(15)
    peer.sendall(b'\x00\xff\r\n')
    peer.shutdown(socket.SHUT_WR)
    with peer.makefile('rb') as reply:
        return reply.read()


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

    def test_windows_public_gate_and_required_network(self):
        for mode in (['--guest-dial'], ['--guest-listen', '127.0.0.1:9000']):
            for private, flags in [(False, ['--network']), (True, [])]:
                argv = ['crank-stream', 'missing.crk', '--peer', '127.0.0.1:8080', *mode, *flags]
                with patch.object(sys, 'argv', argv), patch.object(sys, 'stderr', io.StringIO()) as err, \
                        patch.object(run, 'os') as platform, self.assertRaises(SystemExit) as failure:
                    platform.name = 'nt'
                    run.main(_windows_requests=private)
                self.assertEqual(failure.exception.code, 2)
                self.assertIn('require POSIX and --network', err.getvalue())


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
            next_client.settimeout(15 if os.name == 'nt' else 2)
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
                    self.assertEqual(run.main(_windows_requests=os.name == 'nt'), 0)
                self.assertEqual(reply.result(timeout=15), b'\x00\xff\r\n')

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
                    if os.name == 'nt':
                        launcher = [sys.executable, '-c', 'from tools.connected_stream import run; '
                                    'raise SystemExit(run.main(_windows_requests=True))']
                    result = subprocess.run([*launcher, source, '--backend', backend, '--network',
                                             '--guest-dial', '--peer', peer],
                                            cwd=run.ROOT, capture_output=True, timeout=30)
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
                                    capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 31, result.stderr)
            with subprocess.Popen([sys.executable, run.ROOT / 'crank-stream', self.path, '--backend', backend,
                                   '--network', '--connect', peer, '--peer', peer],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as host:
                with server.accept()[0] as remote:
                    remote.settimeout(15)
                    self.assertEqual(remote.recv(1), b'')
                _, err = host.communicate(timeout=15)
                self.assertEqual(host.returncode, 31, err)
