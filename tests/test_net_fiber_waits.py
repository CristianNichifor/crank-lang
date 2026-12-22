"""Exercise cooperative waits with deterministic scheduler wakeups."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class FiberWaitTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix", "uses POSIX pipe and socketpair")
    def test_deadlines_spurious_wakes_and_failure(self):
        with tempfile.TemporaryDirectory() as work:
            exe = Path(work) / "waits"
            subprocess.run(["clang", "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror",
                            "-I", ROOT / "runtime/c", ROOT / "tests/support/net-fiber-waits.c",
                            "-o", exe], check=True, timeout=60)
            subprocess.run([exe], check=True, timeout=10)
