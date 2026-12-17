"""core.fs size and resize: the same answers on every backend and under --wasi."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/fixtures/fs-metadata.crk'
BACKENDS = ('interpreter', 'native', 'wasm', 'direct-wasm')
EXPECTED = b'12\n5\n8\n8\n8 104 111 0 0\nfile is not writable\n'


class FileMetadataTests(unittest.TestCase):
    def test_size_and_resize_agree_on_all_backends(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                run = subprocess.run([sys.executable, ROOT / 'crank', 'run', '--backend', backend, FIXTURE],
                                     cwd=folder, capture_output=True, timeout=300)
                self.assertEqual(run.returncode, 1, run.stderr.decode())
                self.assertEqual(run.stdout, EXPECTED)
                self.assertEqual(list(Path(folder).iterdir()), [])

    def test_size_and_resize_agree_under_wasi(self):
        for backend in ('clang', 'direct'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                out, root = Path(folder) / 'out', Path(folder) / 'root'
                root.mkdir()
                built = subprocess.run([sys.executable, ROOT / 'crank', 'build', FIXTURE, '-o', out, '--target', 'wasm',
                                        '--wasi', '--wasm-backend', backend], capture_output=True, text=True, timeout=180)
                self.assertEqual(built.returncode, 0, built.stderr)
                run = subprocess.run(['node', ROOT / 'tools/wasi-run.mjs', f'--dir={root}::.', out / 'module.wasm'],
                                     cwd=root, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
                self.assertEqual(run.returncode, 1, run.stderr.decode())
                self.assertEqual(run.stdout, EXPECTED)
                self.assertEqual(list(root.iterdir()), [])


if __name__ == '__main__':
    unittest.main()
