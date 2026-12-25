"""A single affine network grant can authorize several ordered guest sessions."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from tools.connected_stream import run


def bind(resources, host='127.0.0.1'):
    sock = resources.enter_context(socket.socket(socket.AF_INET6 if ':' in host else socket.AF_INET))
    sock.bind((host, 0))
    sock.settimeout(20)
    prefix = f'[{host}]' if ':' in host else host
    return sock, f'{prefix}:{sock.getsockname()[1]}'


def program(peers, local=None):
    calls = []
    for i, peer in enumerate(peers):
        call = (f'net.dial_next(mut group, peer{i})' if local is None else
                f'net.accept_next(mut group, here, peer{i})')
        calls.append(f'''    let peer{i} = net_address.parse_endpoint("{peer}") catch return 1
    {call} catch |why| {{
        print(error_name(why))
        return 2
    }}
    let n{i} = net.receive(mut group, mut data[{i}..{i+1}]) catch return 3
    if n{i} != 1 {{ return 4 }}
    let sent{i} = net.send(mut group, data[0..{i+1}]) catch return 5
    if sent{i} != {i+1} {{ return 6 }}
    net.disconnect(mut group) catch return 7
''')
    declaration = f'    let here = net_address.parse_endpoint("{local}") catch return 1\n' if local else ''
    return '''import "core:host"
import "core:net"
import "core:net_address"

fn main(system: host.Host) -> i32 {
    mut group = net.batch(move system) catch return 8
    defer net.discard_batch(move group)
    mut data = [9]u8 { repeat 0 }
''' + declaration + ''.join(calls) + '''    return 0
}
'''


def respond(client, value):
    client.settimeout(15)
    client.sendall(bytes([value]))
    data = b''
    while chunk := client.recv(32):
        data += chunk
    return data


def answer(server, value):
    with server.accept()[0] as client:
        return respond(client, value)


class BatchOwnershipTests(unittest.TestCase):
    def test_client_requires_cleanup_and_keeps_its_peer_private(self):
        from crank_lang.frontend.frontend import Fault
        from tools.checks.conformance import checked
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'main.crk'
            for body, code in [
                ('', 'E331'),
                ('let q = client.peer', 'E206'),
                ('tcp.discard(move client) try tcp.close(move client)', 'E160'),
            ]:
                source.write_text('import "core:tcp"\nimport "core:net"\nimport "core:net_address"\n'
                                  'fn main(system: Host) -> net.Error!void {\n'
                                  '    let peer = net_address.parse_endpoint("127.0.0.1:8001") catch return\n'
                                  '    let client = try tcp.connect(move system, peer)\n' + body + '\n}\n')
                with self.subTest(body=body), self.assertRaises(Fault) as caught:
                    checked(source)
                self.assertEqual(caught.exception.diagnostic.code, code)

    def test_batch_is_opaque_and_affine(self):
        from crank_lang.frontend.frontend import Fault
        from tools.checks.conformance import checked
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'main.crk'
            for body, code in [
                ('', 'E331'),
                ('let q = group.control', 'E206'),
                ('net.discard_batch(move group) net.discard_batch(move group)', 'E160'),
            ]:
                source.write_text('import "core:host"\nimport "core:net"\n'
                                  'fn main(system: host.Host) -> net.Error!void {\n'
                                  '    let group = try net.batch(move system)\n' + body + '\n}\n')
                with self.subTest(body=body), self.assertRaises(Fault) as caught:
                    checked(source)
                self.assertEqual(caught.exception.diagnostic.code, code)


@unittest.skipUnless(os.name == 'nt' or (os.name == 'posix' and hasattr(socket, 'MSG_DONTWAIT')),
                     'Windows or POSIX guest endpoint requests')
class BatchTests(unittest.TestCase):
    def setUp(self):
        self.resources = ExitStack()
        self.addCleanup(self.resources.close)
        self.path = Path(self.resources.enter_context(tempfile.TemporaryDirectory())) / 'client.crk'

    def args(self, backend, peers, local=None):
        mode = ['--guest-listen', local] if local else ['--guest-dial']
        argv = [str(run.ROOT / 'crank-stream'), str(self.path), '--network', '--backend', backend,
                '--timeout', '15', *mode, '--peer', peers[0]]
        for peer in peers[1:]:
            argv.extend(['--also-peer', peer])
        return argv

    def launch(self, argv):
        return subprocess.run([sys.executable, *argv], timeout=45, capture_output=True)

    def test_reconnect_after_refused_setup_and_partial_eof(self):
        source = (run.ROOT / 'tests/fixtures/tcp-reconnect.crk').read_text()
        connect = socket.socket.connect
        for backend in ('native', 'interpreter', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend), ExitStack() as stack:
                listener, peer = bind(stack)
                listener.listen(2)
                self.path.write_text(source.replace('127.0.0.1:8001', peer))
                attempts = []

                def refuse_once(stream, address):
                    attempts.append(address)
                    if len(attempts) == 1:
                        raise ConnectionRefusedError()
                    connect(stream, address)

                def serve():
                    replies = []
                    for data in (b'ab', b'c'):
                        with listener.accept()[0] as client:
                            client.settimeout(10)
                            client.sendall(data)
                            client.shutdown(socket.SHUT_WR)
                            with client.makefile('rb') as reader:
                                replies.append(reader.read())
                    return replies

                argv = self.args(backend, [peer, peer]) + ['--dial-retries', '1']
                with ThreadPoolExecutor(1) as pool, patch.object(socket.socket, 'connect', refuse_once), \
                        patch.object(sys, 'argv', argv), patch.object(run.signal, 'signal'):
                    reply = pool.submit(serve)
                    self.assertEqual(run.main(), 0)
                    self.assertEqual(reply.result(), [b'ab', b'c'])
                self.assertEqual(attempts, [listener.getsockname()] * 3)

    def test_retry_limit_and_shared_deadline(self):
        peer = '127.0.0.1:8001'
        for retries, failure, count in [(0, ConnectionRefusedError, 1),
                                        (2, ConnectionRefusedError, 3),
                                        (2, PermissionError, 1), (2, TimeoutError, 1)]:
            batch = run.EndpointBatch([peer, peer], None, retries)
            with patch.object(run, 'outbound_stream', side_effect=failure) as opening, \
                    patch.object(run.time, 'sleep') as sleep, self.assertRaises(failure):
                batch._dial(batch.grants[0], self.resources, lambda: 5)
            self.assertEqual(opening.call_count, count)
            self.assertEqual(sleep.call_count, count - 1)
        batch = run.EndpointBatch([peer, peer], None, 7)
        with patch.object(run, 'outbound_stream', side_effect=ConnectionRefusedError) as opening, \
                patch.object(run.time, 'sleep') as sleep, self.assertRaises(TimeoutError):
            batch._dial(batch.grants[0], self.resources, Mock(side_effect=[1, 0.001, TimeoutError]))
        sleep.assert_called_once_with(0.001)
        self.assertEqual(opening.call_count, 1)

    def test_one_guest_retains_bytes_across_different_outbound_streams(self):
        for backend in ('native', 'interpreter'):
            with self.subTest(backend=backend), ExitStack() as stack:
                a, first = bind(stack)
                b, second = bind(stack)
                a.listen(1)
                b.listen(1)
                self.path.write_text(program([first, second]))
                with ThreadPoolExecutor(2) as pool:
                    replies = [pool.submit(answer, a, 255), pool.submit(answer, b, 0)]
                    result = self.launch(self.args(backend, [first, second]))
                    self.assertEqual(result.returncode, 0, (result.stderr, result.stdout))
                    self.assertEqual([r.result() for r in replies], [b'\xff', b'\xff\0'])

    def test_one_listener_checked_against_distinct_peers_in_order(self):
        for backend in ('native', 'interpreter'):
            with self.subTest(backend=backend), ExitStack() as stack, ThreadPoolExecutor(1) as pool:
                server, local = bind(stack)
                dest = server.getsockname()
                server.close()
                a, first = bind(stack)
                b, second = bind(stack)
                self.path.write_text(program([first, second], local))
                argv = self.args(backend, [first, second], local)
                replies = []
                listen = socket.socket.listen

                def connect():
                    a.connect(dest)
                    first_reply = respond(a, 0)
                    b.connect(dest)
                    return first_reply, respond(b, 255)

                def started(listener, pending):
                    listen(listener, pending)
                    replies.append(pool.submit(connect))

                with patch.object(socket.socket, 'listen', started), patch.object(sys, 'argv', argv), \
                        patch.object(run.signal, 'signal'), patch.object(socket, 'getaddrinfo', side_effect=AssertionError):
                    self.assertEqual(run.main(), 0)
                self.assertEqual(len(replies), 1)
                self.assertEqual(replies[0].result(), (b'\0', b'\0\xff'))

    def test_second_refusal_cannot_replay_or_contact_another_peer(self):
        for backend in ('native', 'interpreter'):
            with self.subTest(backend=backend), ExitStack() as stack:
                a, first = bind(stack)
                b, second = bind(stack)
                a.listen(1)
                b.listen(1)
                self.path.write_text(program([first, first]))
                with ThreadPoolExecutor(1) as pool:
                    reply = pool.submit(answer, a, 42)
                    result = self.launch(self.args(backend, [first, second]) + ['--dial-retries', '2'])
                    self.assertEqual(reply.result(), b'*')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b'differs from next grant', result.stderr)
                self.assertIn(b'ConnectionNotGranted', result.stdout)
                for sock in (a, b):
                    sock.setblocking(False)
                    with self.assertRaises(BlockingIOError):
                        sock.accept()

    def test_invalid_last_grant_or_missing_permission_prevents_first_connect(self):
        a, first = bind(self.resources)
        a.listen(1)
        a.setblocking(False)
        self.path.write_text(program([first, first]))
        valid = self.args('interpreter', [first, first])
        for argv in [self.args('interpreter', [first, '0.0.0.0:90']), self.args('native', [first] * 9),
                     valid + ['--request-bytes', '1'], valid + ['--idle-timeout', '1'],
                     [arg for arg in valid if arg != '--network']]:
            self.assertNotEqual(self.launch(argv).returncode, 0)
            with self.assertRaises(BlockingIOError):
                a.accept()

    def test_eight_ordered_grants_and_no_ninth_connection(self):
        server, peer = bind(self.resources)
        server.listen(1)
        self.path.write_text(program([peer] * 9))
        with ThreadPoolExecutor(1) as pool:
            replies = pool.submit(lambda: [answer(server, i) for i in range(8)])
            result = self.launch(self.args('native', [peer] * 8))
            self.assertEqual(replies.result(), [bytes(range(i + 1)) for i in range(8)])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'grants exhausted', result.stderr)
        self.assertIn(b'ConnectionNotGranted', result.stdout)
        server.setblocking(False)
        with self.assertRaises(BlockingIOError):
            server.accept()

    def test_deadline_closes_an_idle_connection_and_does_not_consume_the_next(self):
        a, first = bind(self.resources)
        b, second = bind(self.resources)
        a.listen(1)
        b.listen(1)
        self.path.write_text(program([first, second]))
        argv = self.args('native', [first, second])
        argv[argv.index('--timeout') + 1] = '2'
        with subprocess.Popen([sys.executable, *argv], stdout=subprocess.PIPE, stderr=subprocess.PIPE) as guest:
            with a.accept()[0] as client:
                client.settimeout(10)
                self.assertEqual(client.recv(1), b'')
            _, err = guest.communicate(timeout=10)
        self.assertNotEqual(guest.returncode, 0)
        self.assertRegex(err, b'timed out|deadline expired')
        b.setblocking(False)
        with self.assertRaises(BlockingIOError):
            b.accept()

    def test_release_before_first_request_contacts_no_peer(self):
        server, peer = bind(self.resources)
        server.listen(1)
        server.setblocking(False)
        self.path.write_text('''import "core:host"
import "core:net"

fn main(system: host.Host) -> i32 {
    let group = net.batch(move system) catch return 8
    net.discard_batch(move group)
    return 0
}
''')
        for backend in ('native', 'interpreter'):
            with self.subTest(backend=backend):
                result = self.launch(self.args(backend, [peer, peer]))
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(b'missing batch request', result.stderr)
                with self.assertRaises(BlockingIOError):
                    server.accept()

    def test_batch_and_single_grants_cannot_be_substituted(self):
        a, peer = bind(self.resources)
        a.listen(1)
        a.setblocking(False)
        for backend in ('native', 'interpreter'):
            for mode in ('single', 'batch'):
                argv = self.args(backend, [peer] if mode == 'single' else [peer, peer])
                self.path.write_text(program([peer]) if mode == 'single' else '''import "core:host"
import "core:net"
import "core:net_address"

fn main(system: host.Host) -> i32 {
    let peer = net_address.parse_endpoint("''' + peer + '''") catch return 1
    let conn = net.dial(move system, peer) catch return 2
    net.discard(move conn)
    return 0
}
''')
                self.assertNotEqual(self.launch(argv).returncode, 0)
                with self.assertRaises(BlockingIOError):
                    a.accept()

    def test_project_permission_denial_precedes_any_socket_attempt(self):
        a, peer = bind(self.resources)
        a.listen(1)
        a.setblocking(False)
        self.path.write_text(program([peer]))
        self.path.with_name('crank.toml').write_text('[permissions]\nproject = ["output"]\n')
        for backend in ('native', 'interpreter'):
            result = self.launch(self.args(backend, [peer, peer]))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b'uses network, which its permissions do not allow', result.stderr)
            with self.assertRaises(BlockingIOError):
                a.accept()

    def test_early_guest_exit_closes_active_socket_without_using_remaining_grant(self):
        a, first = bind(self.resources)
        b, second = bind(self.resources)
        a.listen(1)
        b.listen(1)
        self.path.write_text(program([first, second]).replace(
            'net.disconnect(mut group) catch return 7', 'if sent0 == 1 { return 61 }', 1))
        with ThreadPoolExecutor(1) as pool:
            reply = pool.submit(answer, a, 17)
            result = self.launch(self.args('native', [first, second]))
            self.assertEqual(reply.result(), b'\x11')
        self.assertEqual(result.returncode, 61, result.stderr)
        b.setblocking(False)
        with self.assertRaises(BlockingIOError):
            b.accept()

    def test_large_transfers_cross_pipe_boundaries_and_empty_reads_distinguish_eof(self):
        server, peer = bind(self.resources)
        server.listen(1)
        self.path.write_text('''import "core:host"
import "core:net"
import "core:net_address"

fn main(system: host.Host) -> i32 {
    let peer = net_address.parse_endpoint("''' + peer + '''") catch return 1
    mut group = net.batch(move system) catch return 2
    defer net.discard_batch(move group)
    net.dial_next(mut group, peer) catch return 3
    mut heap = system_allocator()
    mut data = buffer.fill(mut heap, 65536, 0 as u8) catch return 13
    let empty = net.receive(mut group, mut data[0..0]) catch return 4
    if empty != 0 { return 5 }
    mut offset: usize = 0
    while offset < data.len {
        let n = net.receive(mut group, mut data[offset..]) catch return 6
        if n == 0 or n > 65535 { return 7 }
        offset += n
    }
    let eof = net.receive(mut group, mut data) catch return 8
    if eof != 0 { return 9 }
    offset = 0
    while offset < data.len {
        let n = net.send(mut group, data[offset..]) catch return 10
        if n == 0 or n > 65535 { return 11 }
        offset += n
    }
    net.disconnect(mut group) catch return 12
    return 0
}
''')
        payload = bytes(range(256)) * 256

        def respond_large():
            with server.accept()[0] as client:
                client.settimeout(15)
                client.sendall(payload)
                client.shutdown(socket.SHUT_WR)
                with client.makefile('rb') as reply:
                    return reply.read()

        with ThreadPoolExecutor(1) as pool:
            reply = pool.submit(respond_large)
            result = self.launch(self.args('native', [peer, peer]))
            self.assertEqual(result.returncode, 0, (result.stderr, result.stdout))
            self.assertEqual(reply.result(), payload)
