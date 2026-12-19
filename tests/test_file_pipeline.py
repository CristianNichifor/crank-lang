"""A file stays on the caller while two pure scans run as a group."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.native_build import host_target


ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / 'applications/file_pipeline/main.crk'
CRANK = [sys.executable, ROOT / 'crank']
BLOCK = 8192


def reference(data):
    words = data.split()
    longest = max(map(len, words), default=0)
    lines = data.count(b'\n')
    return f'bytes {len(data)} lines {lines} words {len(words)} longest {longest}\n'.encode()


class FilePipelineTests(unittest.TestCase):
    def test_scans_run_beside_one_another_without_file_tasks(self):
        report = json.loads(subprocess.check_output([*CRANK, 'effects', APP], timeout=60))
        self.assertEqual([(t['function'], t['task'], t['runs'], t['beside']) for t in report['tasks']],
                         [('pair', 'a', 'pool', ['b']), ('pair', 'b', 'pool', ['a'])])

    def test_named_file_on_each_backend(self):
        with tempfile.TemporaryDirectory() as folder:
            data = b'\x00\xff \r\n' + b'a' * BLOCK + b'\tlast'
            path = Path(folder) / 'data file'
            path.write_bytes(data)
            for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
                with self.subTest(backend=backend):
                    budget = ['--steps', '1000000'] if backend == 'interpreter' else []
                    result = subprocess.run([*CRANK, 'run', '--backend', backend, *budget, APP, '--', path],
                                            capture_output=True, timeout=120)
                    self.assertEqual((result.returncode, result.stdout), (0, reference(data)), result.stderr)

    def test_threaded_and_sequential_native_agree_on_boundaries_and_errors(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'input'
            for threads in (1, 2):
                out = Path(folder) / str(threads)
                subprocess.run([*CRANK, 'build', APP, '--target', 'native', '--native-artifact', 'exe',
                                '--threads', str(threads), '-o', out], check=True, capture_output=True, timeout=120)
                program = out / host_target().program_name
                for data in (b'', b'\r\n', b'k' * BLOCK, b'z ' * BLOCK,
                             b'a' * (BLOCK - 1) + b'\r\n' + b'b' * (BLOCK * 4) + b'\v\x00',
                             bytes(range(256)) * 1024):
                    with self.subTest(threads=threads, size=len(data)):
                        path.write_bytes(data)
                        result = subprocess.run([program, path], capture_output=True, timeout=30)
                        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, reference(data), b''))
                path.unlink()
                for args in ([], [path], [path, path]):
                    with self.subTest(threads=threads, arguments=len(args)):
                        result = subprocess.run([program, *args], capture_output=True, timeout=30)
                        self.assertEqual((result.returncode, result.stdout), (1, b''))
                        self.assertIn(b'usage:' if len(args) != 1 else b'no such file', result.stderr.lower())
