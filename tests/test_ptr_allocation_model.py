"""Interpreter allocation model for base:ptr (UNSAFE-MODEL-DESIGN sections 5.3 and 7).

ptr.of and ptr.of_mut have no compiled lowering yet, so these fixtures live
outside tests/pass and tests/trap and run on the interpreter only. The first
line of each names the printed values, then the trap code if it traps.
"""
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "unsafe_interpreter"


def run(path):
    done = subprocess.run([sys.executable, str(ROOT / "uni.py"), "run", str(path)],
                          capture_output=True, text=True, cwd=ROOT, timeout=120)
    output = done.stdout + done.stderr
    printed = [line for line in done.stdout.splitlines() if line and not line.startswith("[")]
    trap = re.search(r"error\[(R\d{3})\]", output)
    return printed + ([trap.group(1)] if trap else [])


class PointerAllocationModelTests(unittest.TestCase):
    def test_fixtures(self):
        fixtures = sorted(FIXTURES.glob("*.uni"))
        self.assertTrue(fixtures)
        for path in fixtures:
            expected = path.read_text().splitlines()[0].removeprefix("// expect: ").split()
            with self.subTest(fixture=path.name):
                self.assertEqual(run(path), expected)

    def test_compiled_backends_reject_ptr_of(self):
        source = FIXTURES / "ptr-of-local.uni"
        import tempfile
        with tempfile.TemporaryDirectory() as scratch:
            done = subprocess.run([sys.executable, str(ROOT / "uni.py"), "build", str(source),
                                   "--target", "native", "-o", scratch],
                                  capture_output=True, text=True, cwd=ROOT, timeout=300)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("E130", done.stdout + done.stderr)


if __name__ == "__main__":
    unittest.main()
