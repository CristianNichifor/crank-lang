"""Scripted cache misses and absolute deadlines in the Linux read_at adapters."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(sys.platform == "linux", "Linux positioned reads")
class PositionedNowaitTests(unittest.TestCase):
    def test_deadlines_across_cache_misses_partial_reads_and_fallbacks(self):
        libc = os.confstr("CS_GNU_LIBC_VERSION") if "CS_GNU_LIBC_VERSION" in os.confstr_names else None
        if not libc or tuple(map(int, libc.split()[-1].split(".")[:2])) < (2, 26):
            self.skipTest("preadv2 requires glibc 2.26")
        with tempfile.TemporaryDirectory() as folder:
            probe = Path(folder) / "probe"
            subprocess.run(["clang", "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", "-Wno-unused-function",
                            "-I", ROOT / "runtime/c", ROOT / "tests/support/positioned-nowait.c", "-o", probe],
                           check=True, timeout=30)
            subprocess.run([probe], check=True, timeout=10)
