"""One WASI guest can poll several independently granted TCP streams."""
from contextlib import ExitStack
from importlib.util import find_spec
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from test_connected_stream import pair, receive
from tools.wasi_socket.host import run

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / 'tests/fixtures/stream-native-grants.crk'


@unittest.skipUnless(find_spec('wasmtime'), 'requires Python Wasmtime')
class WasiGrantTests(unittest.TestCase):
    def build(self, stack, backend, source=SOURCE):
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        module = directory / backend
        cmd = [sys.executable, ROOT / 'crank', 'build', source, '--target', 'wasm', '--wasi',
               '--wasi-grants', '--wasm-backend', backend, '-o', module]
        result = subprocess.run(cmd, capture_output=True, timeout=90)
        self.assertEqual(result.returncode, 0, result.stderr)
        return module / 'module.wasm'

    def launch(self, module, sockets):
        for stream, _, _ in sockets:
            stream.setblocking(True)
        cmd = [sys.executable, '-m', 'tools.wasi_socket.run', module, '--connected-fd',
               str(sockets[0][0].fileno()), '--peer', sockets[0][2]]
        for stream, _, peer in sockets[1:]:
            cmd.extend(['--grant-fd', f'{stream.fileno()},{peer}'])
        return subprocess.Popen(cmd, cwd=ROOT, pass_fds=tuple(s[0].fileno() for s in sockets),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    @unittest.skipUnless(os.name == 'posix', 'requires inherited sockets')
    def test_write_while_two_peers_stall_then_resume_reads(self):
        for backend in ('direct', 'clang'):
            with self.subTest(backend=backend), ExitStack() as stack:
                module = self.build(stack, backend)
                sockets = [stack.enter_context(pair()) for _ in range(3)]
                with self.launch(module, sockets) as proc:
                    try:
                        for stream, _, _ in sockets:
                            stream.close()
                        marker = receive(sockets[2][1], 1)
                        if marker == b'!':
                            sockets[1][1].sendall(b'b')
                            sockets[0][1].sendall(b'a')
                        out, err = proc.communicate(timeout=15)
                        self.assertEqual((proc.returncode, out, err), (0, b'', b''))
                        self.assertEqual(marker, b'!')
                        for _, peer, _ in sockets:
                            self.assertEqual(peer.recv(1), b'')
                    finally:
                        if proc.poll() is None:
                            proc.kill()

    @unittest.skipUnless(os.name == 'posix', 'requires inherited sockets')
    def test_wrong_peer_and_duplicate(self):
        with ExitStack() as stack:
            module = self.build(stack, 'direct')
            first, second = [stack.enter_context(pair()) for _ in range(2)]
            alias = stack.enter_context(first[0].dup())
            for extra, message in (((alias, first[1], first[2]), b'distinct sockets'),
                                   ((second[0], second[1], first[2]), b'endpoint not granted')):
                with self.launch(module, [first, extra]) as proc:
                    _, err = proc.communicate(timeout=15)
                    self.assertEqual(proc.returncode, 1)
                    self.assertIn(message, err)

    @unittest.skipUnless(os.name == 'posix', 'requires inherited sockets')
    def test_timeout_resume_cancel_and_retirement(self):
        for backend in ('direct', 'clang'):
            with self.subTest(backend=backend), ExitStack() as stack:
                module = self.build(stack, backend, SOURCE.with_name('wasi-grants-resume.crk'))
                sockets = [stack.enter_context(pair()) for _ in range(2)]
                sockets[0][1].sendall(b'a')
                with self.launch(module, sockets) as proc:
                    try:
                        for stream, _, _ in sockets:
                            stream.close()
                        marker = receive(sockets[1][1], 1)
                        if marker == b'!':
                            sockets[0][1].sendall(b'b')
                        out, err = proc.communicate(timeout=15)
                        self.assertEqual((proc.returncode, out, err), (0, b'', b''))
                        self.assertEqual(marker, b'!')
                    finally:
                        if proc.poll() is None:
                            proc.kill()

    def test_missing_slot_refused_and_caller_retains_sockets(self):
        with ExitStack() as stack:
            module = self.build(stack, 'direct')
            sockets = [stack.enter_context(pair()) for _ in range(2)]
            for stream, _, _ in sockets:
                stream.setblocking(True)
            self.assertEqual(run(module, grants=[s[0] for s in sockets]), 3)
            for stream, peer, _ in sockets:
                stream.sendall(b'x')
                self.assertEqual(receive(peer, 1), b'x')
