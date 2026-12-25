"""Hosted Wasm network grants over real loopback TCP on Windows and POSIX."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from itertools import product
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_net_batch import answer, program, respond
from test_net_endpoints import bound, exchange, guest
from tools.connected_stream import run


BACKENDS = ('wasm', 'direct-wasm')
ECHO = run.ROOT / 'tests/fixtures/stream-net.crk'


def command(path, backend, peer, *args):
    return [str(run.ROOT / 'crank-stream'), str(path), '--backend', backend,
            '--timeout', '60', '--peer', peer, *args]


def launch(argv):
    return subprocess.run([sys.executable, *argv], timeout=120, capture_output=True)


def echo(server):
    with server.accept()[0] as client:
        return exchange(client)


class WasmNetworkTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'main.crk'

    def assert_uncontacted(self, server):
        server.setblocking(False)
        with self.assertRaises(BlockingIOError):
            server.accept()

    def enable_workers(self, argv):
        # Exercise the same socket negotiation after a real pool submission.
        helper = ECHO.with_name('wasm-worker-batch.crk').read_text().split('fn main(')[0]
        source = self.path.read_text().replace('        print(error_name(why))', '')
        setup = """    mut probe = [2]u8 { 0, 1 }
    transform(task.parallel(system), mut probe) catch return 91
    if probe[0] != 1 or probe[1] != 0 { return 92 }
"""
        self.path.write_text(source.replace('fn main(', helper[helper.index('fn toggle('):] + 'fn main(')
                             .replace('-> i32 {\n', '-> i32 {\n' + setup))
        argv.extend(['--workers', '2'])

    def test_connect_and_guest_dial_binary_half_close(self):
        for backend, (dial, workers) in product(BACKENDS, ((False, False), (True, False), (True, True))):
            with self.subTest(backend=backend, dial=dial, workers=workers), ExitStack() as stack:
                server, peer = bound(stack)
                server.listen(1)
                if dial:
                    guest(self.path, peer)
                    argv = command(self.path, backend, peer, '--network', '--guest-dial')
                    expected = b'\0\xff\r\n'
                else:
                    argv = command(ECHO, backend, peer, '--network', '--connect', peer)
                    expected = b'ready\n\0\xff\r\ndone\n'
                if workers:
                    self.enable_workers(argv)
                with ThreadPoolExecutor(1) as pool:
                    reply = pool.submit(echo, server)
                    result = launch(argv)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(reply.result(), expected)

    def test_guest_listen_once_and_ordered_batch(self):
        for backend, batch, workers in product(BACKENDS, (False, True), (False, True)):
            with self.subTest(backend=backend, batch=batch, workers=workers), ExitStack() as stack:
                reserve, local = bound(stack)
                address = reserve.getsockname()
                first, peer = bound(stack)
                argv = command(self.path, backend, peer, '--network', '--guest-listen', local)
                if batch:
                    second, other = bound(stack)
                    self.path.write_text(program([peer, other], local))
                    argv.extend(['--also-peer', other, '--clock'])
                else:
                    guest(self.path, peer, local)

                if workers:
                    self.enable_workers(argv)

                def connect():
                    first.connect(address)
                    if not batch:
                        return exchange(first)
                    reply = respond(first, 255)
                    second.connect(address)
                    return reply, respond(second, 0)

                # Keep the port reserved through compilation, then start real
                # clients only after the launcher has successfully called listen.
                bind, listen = socket.socket.bind, socket.socket.listen
                replies = []
                pool = stack.enter_context(ThreadPoolExecutor(1))

                def release_and_bind(server, target):
                    reserve.close()
                    bind(server, target)

                def started(server, backlog):
                    listen(server, backlog)
                    replies.append(pool.submit(connect))

                with patch.object(socket.socket, 'bind', release_and_bind), \
                        patch.object(socket.socket, 'listen', started), \
                        patch.object(sys, 'argv', argv), patch.object(run.signal, 'signal'):
                    self.assertEqual(run.main(), 0)
                self.assertEqual(len(replies), 1)
                self.assertEqual(replies[0].result(), (b'\xff', b'\xff\0') if batch else b'\0\xff\r\n')

    def test_batch_dial_order_and_second_request_mismatch(self):
        for backend, mismatch in product(BACKENDS, (False, True)):
            with self.subTest(backend=backend, mismatch=mismatch), ExitStack() as stack:
                a, first = bound(stack)
                b, second = bound(stack)
                a.listen(1)
                b.listen(1)
                self.path.write_text(program([first, first if mismatch else second]))
                argv = command(self.path, backend, first, '--network', '--guest-dial', '--also-peer', second)
                with ThreadPoolExecutor(2) as pool:
                    reply = pool.submit(answer, a, 0)
                    if not mismatch:
                        next_reply = pool.submit(answer, b, 255)
                    result = launch(argv)
                    self.assertEqual(reply.result(), b'\0')
                    if mismatch:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn(b'differs from next grant', result.stderr)
                        self.assertIn(b'ConnectionNotGranted', result.stdout + result.stderr)
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(next_reply.result(), b'\0\xff')
                self.assert_uncontacted(a)
                self.assert_uncontacted(b)

    def test_refused_first_dial_stops_batch(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend), ExitStack() as stack:
                reserve, refused = bound(stack)
                server, second = bound(stack)
                server.listen(1)
                self.path.write_text(program([refused, second]))
                # A bound, non-listening port can time out on macOS. Dial a
                # closed port so the guest receives an actual refusal.
                reserve.close()
                result = launch(command(self.path, backend, refused, '--network', '--guest-dial',
                                        '--also-peer', second))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b'ConnectionOpenFailed', result.stdout + result.stderr)
                self.assert_uncontacted(server)

    def test_missing_network_and_mismatched_single_grant_do_not_connect(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend), ExitStack() as stack:
                server, peer = bound(stack)
                other, requested = bound(stack)
                server.listen(1)
                other.listen(1)
                guest(self.path, requested)
                for argv, reason in [
                        (command(ECHO, backend, peer, '--connect', peer), b'explicit --network'),
                        (command(self.path, backend, peer, '--network', '--guest-dial'),
                         b'request differs from grant')]:
                    result = launch(argv)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(reason, result.stderr)
                    self.assert_uncontacted(server)
                    self.assert_uncontacted(other)
