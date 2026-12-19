"""Private Windows handle inheritance, with deterministic host failure injection."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class WindowsSpawn(unittest.TestCase):
    def exercise(self, name):
        with tempfile.TemporaryDirectory() as folder:
            exe = Path(folder) / "process probe.exe"
            subprocess.run(["clang", "-std=c11", "-Wall", "-Wextra", "-Werror",
                            "-I", ROOT / "runtime/c", ROOT / "tests/support" / name, "-o", exe],
                           cwd=folder, check=True, timeout=30)
            subprocess.run([exe], cwd=folder, check=True, timeout=20)
            for capture in ("input", "output", "error"):
                self.assertFalse((Path(folder) / capture).exists())

    def test_release_and_error_preservation_at_each_step(self):
        self.exercise("process-win-mock.c")

    def test_bounded_capture_and_failure_cleanup(self):
        self.exercise("process-win-capture.c")

    @unittest.skipUnless(sys.platform == "win32", "requires Windows process handles")
    def test_standard_streams_and_excluded_inheritable_event(self):
        self.exercise("process-win-child.c")
