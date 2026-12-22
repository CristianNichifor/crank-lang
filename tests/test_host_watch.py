"""Poll a granted directory and a file without retaining open handles."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/fixtures/host-watch.crk'


class WatchTests(unittest.TestCase):
    def test_directory_and_file_changes(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                run = subprocess.run(
                    [sys.executable, ROOT / 'crank', 'run', '--backend', backend, FIXTURE],
                    cwd=folder, capture_output=True, timeout=90)
                self.assertEqual(run.returncode, 0, (run.stdout, run.stderr))
                self.assertEqual(run.stdout, b'4\n')
                self.assertEqual(list(Path(folder).iterdir()), [])
