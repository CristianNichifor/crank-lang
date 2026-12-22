"""Private UDP adapter and guest, with loopback peers only."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from io import BytesIO
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools.connected_stream import udp

ROOT = Path(__file__).resolve().parents[1]
GUEST = ROOT / 'tests/fixtures/udp.crk'
HOST = ROOT / 'tools/connected_stream/udp.py'


def run_guest(path, peer, backend):
    return subprocess.run([sys.executable, HOST, path, '--peer', peer, '--backend', backend],
                          capture_output=True, timeout=60)


def bound(stack, family=socket.AF_INET):
    sock = stack.enter_context(socket.socket(family, socket.SOCK_DGRAM))
    sock.bind(('::1' if family == socket.AF_INET6 else '127.0.0.1', 0))
    sock.settimeout(30)
    return sock


class DatagramTests(unittest.TestCase):
    def test_guest(self):
        self.exchange(socket.AF_INET, '127.0.0.1')

    @unittest.skipUnless(socket.has_ipv6, 'IPv6 unavailable')
    def test_ipv6_guest(self):
        with ExitStack() as stack:
            try:
                bound(stack, socket.AF_INET6)
            except OSError as exc:
                self.skipTest(f'IPv6 loopback unavailable: {exc}')
        self.exchange(socket.AF_INET6, '[::1]')

    def exchange(self, family, host):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend, host=host), ExitStack() as stack:
                peer = bound(stack, family)
                other = bound(stack, family)
                address = f'{host}:{peer.getsockname()[1]}'
                path = Path(stack.enter_context(tempfile.TemporaryDirectory())) / 'main.crk'
                path.write_text(GUEST.read_text().replace('127.0.0.1:8080', address))
                pool = stack.enter_context(ThreadPoolExecutor(1))
                guest = pool.submit(run_guest, path, address, backend)
                try:
                    first, client = peer.recvfrom(1024)
                    self.assertEqual(first, b'')
                    other.sendto(b'drop', client)
                    peer.sendto(b'', client)
                    self.assertEqual(peer.recvfrom(1024), (b'next', client))
                    peer.sendto(b'x' * 4096, client)
                    peer.sendto(b'\x00\xff\r\n', client)
                    self.assertEqual(peer.recvfrom(1024), (b'\x00\xff\r\n', client))
                finally:
                    result = guest.result()
                    self.assertEqual(result.returncode, 0, result)

    def test_wrong_grant(self):
        result = run_guest(GUEST, '127.0.0.1:8081', 'interpreter')
        self.assertEqual(result.returncode, 77, result)

    def test_reject_before_socket(self):
        peer = udp.run.endpoint('127.0.0.1:8080')
        for frame in (b'\x06' + peer + bytes(11) + b'!', b'\x12' + peer + bytes(12)):
            sink = BytesIO()
            with patch.object(socket, 'socket') as opened:
                udp.serve(BytesIO(frame), sink, peer, lambda: 1, 1)
                opened.assert_not_called()
            self.assertEqual(sink.getvalue(), udp.DENIED)

    def test_short_send_never_retries_a_suffix(self):
        peer = udp.run.endpoint('127.0.0.1:8080')
        frame = b'\x06' + peer + bytes(12)
        sink = BytesIO()
        with patch.object(socket, 'socket') as opened:
            sock = opened.return_value.__enter__.return_value
            sock.family = socket.AF_INET
            sock.getpeername.return_value = ('127.0.0.1', 8080)
            sock.send.return_value = 1
            udp.serve(BytesIO(frame + b'\x01\0\x03abc'), sink, peer, lambda: 1, 1)
            sock.send.assert_called_once_with(b'abc')
            opened.return_value.__exit__.assert_called_once()
        self.assertEqual(sink.getvalue(), udp.OK + udp.FAILED)

    def test_timeout_recovers_and_oversized_command_ends_session(self):
        with ExitStack() as stack:
            sock = bound(stack)
            peer = udp.run.wire(sock, sock.getsockname())
            frame = b'\x06' + peer + bytes(12)
            source = BytesIO(frame + b'\x02\0\0\x01\0\x01!\x01\xff\xff')
            sink = BytesIO()
            udp.serve(source, sink, peer, lambda: 1, 0.1)
            self.assertEqual(sink.getvalue(), udp.OK + udp.TIMEOUT + udp.OK + udp.FAILED)
            self.assertEqual(sock.recv(10), b'!')
