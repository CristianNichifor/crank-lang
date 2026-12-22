"""Exercise the hosted lock protocol in an isolated working directory."""
import os
from pathlib import Path
import sys
import tempfile
import unittest

from tests.test_dir_capabilities import BACKENDS, crank


class FileLockTests(unittest.TestCase):
    def test_lock_lifetime(self):
        fixture = Path(__file__).resolve().parent / 'fixtures/file-lock.crk'
        for backend in BACKENDS:
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                if backend.endswith('wasm') and sys.platform != 'linux' and not (
                    sys.platform == 'darwin' or
                    sys.platform == 'win32' and os.environ.get('CRANK_NODE_DIR_ADDON')
                ):
                    self.skipTest('Node lacks working-directory create and delete support')
                result = crank('test', fixture, '--backend', backend, cwd=folder)
                self.assertEqual(result.returncode, 0, (result.stdout + result.stderr).decode())
                self.assertEqual(list(Path(folder).iterdir()), [])
