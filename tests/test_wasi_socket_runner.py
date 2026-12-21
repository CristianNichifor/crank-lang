"""Exercise the command-line boundary, including the inherited peer grant."""
from importlib.util import find_spec
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(find_spec('wasmtime'), 'requires Python Wasmtime')
class WasiSocketRunnerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        output = Path(folder.name) / 'build'
        result = subprocess.run([sys.executable, ROOT / 'crank', 'build', ROOT / 'tests/fixtures/stream-net.crk',
                                 '-o', output, '--target', 'wasm', '--wasi', '--wasi-socket',
                                 '--wasm-backend', 'direct'], capture_output=True, timeout=90)
        if result.returncode:
            raise AssertionError(result.stderr)
        cls.module = output / 'module.wasm'

    def setUp(self):
        self.server = socket.socket()
        self.addCleanup(self.server.close)
        self.server.bind(('127.0.0.1', 0))
        self.server.listen()
        self.server.settimeout(15)
        self.peer = '127.0.0.1:%d' % self.server.getsockname()[1]
        self.argv = [sys.executable, '-m', 'tools.wasi_socket.run', str(self.module)]

    def test_explicit_dial(self):
        with subprocess.Popen([*self.argv, '--peer', self.peer, '--connect'], cwd=ROOT,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
            try:
                with self.server.accept()[0] as peer:
                    peer.settimeout(15)
                    peer.sendall(b'\x00\xff\r\n')
                    peer.shutdown(socket.SHUT_WR)
                    data = bytearray()
                    while block := peer.recv(256):
                        data.extend(block)
                    self.assertEqual(data, b'ready\n\x00\xff\r\ndone\n')
                out, err = child.communicate(timeout=15)
                self.assertEqual((child.returncode, out), (0, b''), err)
            finally:
                if child.poll() is None:
                    child.kill()

    @unittest.skipUnless(os.name == 'posix', 'inherited descriptors require POSIX')
    def test_inherited_grant_and_denials(self):
        with socket.create_connection(self.server.getsockname()) as sock, self.server.accept()[0] as peer:
            fd = sock.fileno()

            def invoke(endpoint):
                return subprocess.run([*self.argv, '--peer', endpoint, '--connected-fd', str(fd)],
                                      cwd=ROOT, pass_fds=(fd,), capture_output=True, timeout=30)

            peer.sendall(b'payload')
            peer.shutdown(socket.SHUT_WR)
            refused = invoke(self.peer.replace('127.0.0.1', '127.0.0.2'))
            self.assertIn(b'endpoint not granted', refused.stderr)
            self.assertNotEqual(refused.returncode, 0)
            sock.setblocking(False)
            self.assertIn(b'blocking POSIX socket', invoke(self.peer).stderr)
            self.assertFalse(os.get_blocking(fd))
            sock.setblocking(True)
            result = invoke(self.peer)
            self.assertEqual(result.returncode, 0, result.stderr)
            sock.close()
            peer.settimeout(10)
            with peer.makefile('rb') as reply:
                self.assertEqual(reply.read(), b'ready\npayloaddone\n')
