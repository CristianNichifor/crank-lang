"""Run complete mini-language programs through the four standard stream hosts."""
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = ROOT / "applications/mini_lang/main.crk"


class MiniLangTests(unittest.TestCase):
    def test_program_and_resource_limits(self):
        # The stack reaches its exact limit, reduces to one value, then
        # consumes the remainder of the source budget as a comment.
        full = (b"3 =x " + b"x " * 64 + b"+ " * 63 + b"#").ljust(4096, b".")
        cases = (
            (full, 0, b"192\n"),
            (full + b".", 1, b"byte 4096 program too large\n"),
            (b"1 " * 65, 1, b"byte 128 value stack full\n"),
            (b"42 =n\nn 0 /", 1, b"byte 10 division by zero\n"),
        )
        for backend in ("interpreter", "native", "wasm", "direct-wasm"):
            for source, status, expected in cases:
                with self.subTest(backend=backend, size=len(source)):
                    result = subprocess.run(
                        [sys.executable, ROOT / "crank", "run", "--backend", backend, PROGRAM],
                        cwd=ROOT, input=source, capture_output=True, timeout=60)
                    self.assertEqual((result.returncode, result.stdout), (status, expected), result.stderr)
