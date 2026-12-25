"""Ordered single-use grants on a supervisor-owned TCP listener."""
from contextlib import contextmanager, ExitStack
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import unittest

from test_connected_stream import HOST, receive
from tools.connected_stream import run


def endpoint(sock):
    address, port = sock.getsockname()[:2]
    return f'[{address}]:{port}' if ':' in address else f'{address}:{port}'


@contextmanager
def clients(count=3, address='127.0.0.1'):
    family = socket.AF_INET6 if ':' in address else socket.AF_INET
    with ExitStack() as stack:
        def bound():
            sock = stack.enter_context(socket.socket(family))
            sock.bind((address, 0))
            sock.settimeout(60)
            return sock

        server = bound()
        server.listen(count)
        yield server, [bound() for _ in range(count)]


@contextmanager
def launch(server, peers, backend='interpreter', *, network=True, extra=()):
    fd = server.fileno()
    source = run.ROOT / 'tests/fixtures/stream-net-exact.crk' if network else run.HERE / 'reply.crk'
    args = [sys.executable, HOST, source, '--fd', str(fd), '--accept-local', endpoint(server),
            '--peer', peers[0], '--backend', backend, *extra]
    if network:
        args.append('--network')
    for peer in peers[1:]:
        args.extend(['--next-peer', peer])
    with subprocess.Popen(args, pass_fds=(fd,), stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
        try:
            yield child
        finally:
            if child.poll() is None:
                child.kill()


@unittest.skipUnless(os.name == 'posix', 'requires POSIX descriptor passing')
class PeerTests(unittest.TestCase):
    def assert_pending(self, server, client):
        with server.accept()[0] as queued:
            self.assertEqual(queued.getpeername(), client.getsockname())

    def test_exact_echo_and_grant_exhaustion(self):
        for backend in ('interpreter', 'native'):
            with self.subTest(backend=backend), clients() as (server, group):
                for client in group:
                    client.connect(server.getsockname())
                with launch(server, list(map(endpoint, group[:2])), backend, extra=['--request-bytes', '4']) as child:
                    for client, data in zip(group, (b'a\x00bc', b'\xffxyz')):
                        client.sendall(data)
                        self.assertEqual(receive(client, 4), data)
                        self.assertEqual(client.recv(1), b'')
                    out, err = child.communicate(timeout=60)
                    self.assertEqual((child.returncode, out, err), (0, b'', b''))
                self.assertFalse(os.get_blocking(server.fileno()))
                self.assert_pending(server, group[2])

    @unittest.skipUnless(shutil.which('node') and shutil.which('clang'), 'requires Node and Clang')
    def test_fresh_stdio_guest_and_eof_per_peer(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend), clients(2, '::1') as (server, group):
                server.setblocking(True)
                with launch(server, list(map(endpoint, group)), backend, network=False) as child:
                    for client, data in zip(group, (b'first', b'second')):
                        client.connect(server.getsockname())
                        self.assertEqual(receive(client, 6), b'ready\n')
                        self.assertTrue(os.get_blocking(server.fileno()))
                        client.sendall(data)
                        client.shutdown(socket.SHUT_WR)
                        self.assertEqual(receive(client, len(data) + 6), data + b'done\n')
                    out, err = child.communicate(timeout=60)
                    self.assertEqual((child.returncode, out, err), (0, b'', b''))

    def test_wrong_order_consumes_only_first_connection(self):
        with clients(2) as (server, group):
            for client in reversed(group):
                client.connect(server.getsockname())
            with launch(server, list(map(endpoint, group))) as child:
                out, err = child.communicate(timeout=60)
                self.assertEqual((child.returncode, out), (1, b''))
                self.assertIn(b'endpoint not granted', err)
            self.assertEqual(group[1].recv(1), b'')
            self.assertFalse(os.get_blocking(server.fileno()))
            self.assert_pending(server, group[0])

    def test_failed_guest_does_not_consume_next_grant(self):
        with clients(2) as (server, group):
            for client in group:
                client.connect(server.getsockname())
            with launch(server, list(map(endpoint, group))) as child:
                group[0].sendall(b'ab')
                group[0].shutdown(socket.SHUT_WR)
                out, err = child.communicate(timeout=60)
                self.assertEqual((child.returncode, out, err), (12, b'', b''))
            self.assertEqual(group[0].recv(1), b'')
            self.assert_pending(server, group[1])

    def test_cancel_second_accept_restores_listener(self):
        with clients(2) as (server, group):
            server.setblocking(True)
            first, second = group
            first.connect(server.getsockname())
            with launch(server, list(map(endpoint, group))) as child:
                first.sendall(b'once')
                self.assertEqual(receive(first, 5), b'once')
                # A timed accept switches the shared listener to nonblocking.
                deadline = time.monotonic() + 60
                while os.get_blocking(server.fileno()):
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)
                child.terminate()
                out, err = child.communicate(timeout=60)
                self.assertEqual((child.returncode, out, err), (128 + signal.SIGTERM, b'', b''))
            self.assertTrue(os.get_blocking(server.fileno()))
            second.connect(server.getsockname())
            server.settimeout(60)
            self.assert_pending(server, second)

    def test_validate_all_grants_before_accept(self):
        with clients(2) as (server, group):
            group[0].connect(server.getsockname())
            first, second = map(endpoint, group)
            for suffix, error in (([first], b'only once'), ([second, '[::1]:1'], b'same address family'),
                                  (['0.0.0.0:80'], b'wildcard'), ([second]*8, b'at most 7')):
                with self.subTest(suffix=suffix), launch(server, [first, *suffix]) as child:
                    out, err = child.communicate(timeout=60)
                    self.assertNotEqual(child.returncode, 0)
                    self.assertIn(error, err)
            self.assert_pending(server, group[0])

    def test_next_peer_requires_inherited_listener(self):
        with clients(2) as (server, group):
            first, second = map(endpoint, group)
            for mode in (['--connect', first], ['--fd', '3'], ['--guest-listen', first, '--network']):
                args = [sys.executable, HOST, 'absent.crk', *mode, '--peer', first, '--next-peer', second]
                result = subprocess.run(args, capture_output=True, timeout=60)
                self.assertEqual(result.returncode, 2)
                self.assertIn(b'--next-peer requires', result.stderr)
