"""Migrate both clients in a copy and keep one semantic session alive through repairs."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "applications/parcel_workspace"


class ParcelWorkspaceTests(unittest.TestCase):
    def test_move_rate_mapping_then_update_each_consumer(self):
        with tempfile.TemporaryDirectory() as folder:
            copy = shutil.copytree(APP, Path(folder).resolve() / "workspace")
            command = [sys.executable, "-I", "-S", ROOT / "crank_lang/incremental/compiler_bootstrap.py",
                       ROOT / "tests/support/parcel-workspace.py", copy]
            result = subprocess.run(command, capture_output=True, text=True, timeout=90)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
