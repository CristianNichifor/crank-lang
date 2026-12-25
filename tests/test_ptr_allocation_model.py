"""Interpreter allocation model for base:ptr (docs/design/unsafe-model-design.md sections 5.3 and 7).

Fixtures that behave the same on all four backends live in tests/pass and
tests/trap; those whose trap only the interpreter can detect (bounds,
liveness, loans) stay in tests/unsafe_interpreter. The first line of each
names the printed values, then the trap code if it traps.
"""
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crank_lang.backends.c.native_build import host_target  # noqa: E402

FIXTURES = ROOT / "tests" / "unsafe_interpreter"
FOUR_BACKEND_FIXTURES = ("ptr-of-local", "ptr-of-elements", "ptr-of-slice-parameter",
                         "ptr-write-pointer-first-live", "ptr-of-through-loan",
                         "ptr-of-ref-slice-element", "ptr-of-local-slice", "ptr-of-buffer-field")


def fixture(name):
    path = FIXTURES / f"{name}.crk"
    return path if path.exists() else ROOT / "tests" / "pass" / f"{name}.crk"


def run(path):
    done = subprocess.run([sys.executable, str(ROOT / "crank"), "run", str(path)],
                          capture_output=True, text=True, cwd=ROOT, timeout=120)
    output = done.stdout + done.stderr
    printed = [line for line in done.stdout.splitlines() if line and not line.startswith("[")]
    trap = re.search(r"error\[(R\d{3})\]", output)
    return printed + ([trap.group(1)] if trap else [])


class PointerAllocationModelTests(unittest.TestCase):
    def test_fixtures(self):
        fixtures = sorted(FIXTURES.glob("*.crk")) + [fixture(name) for name in FOUR_BACKEND_FIXTURES]
        self.assertTrue(fixtures)
        for path in fixtures:
            expected = path.read_text().splitlines()[0].removeprefix("// expect: ").split()
            with self.subTest(fixture=path.name):
                self.assertEqual(run(path), expected)

    def build(self, source, *options):
        import tempfile
        with tempfile.TemporaryDirectory() as scratch:
            done = subprocess.run([sys.executable, str(ROOT / "crank"), "build", str(source), *options, "-o", scratch],
                                  capture_output=True, text=True, cwd=ROOT, timeout=300)
            program = Path(scratch) / host_target().program_name
            ran = (subprocess.run([str(program)], capture_output=True, text=True, timeout=60)
                   if done.returncode == 0 and program.exists() else None)
        return done, ran

    def test_native_matches_the_interpreter(self):
        for name in (*FOUR_BACKEND_FIXTURES, "ptr-size-of-pointer"):
            source = fixture(name)
            with self.subTest(fixture=name):
                done, ran = self.build(source, "--target", "native")
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertIsNotNone(ran)
                self.assertEqual(ran.returncode, 0, ran.stderr)
                self.assertEqual(ran.stdout.split(), run(source))

    def test_direct_wasm_matches_the_interpreter(self):
        for name in FOUR_BACKEND_FIXTURES:
            source = fixture(name)
            with self.subTest(fixture=name):
                done = subprocess.run([sys.executable, str(ROOT / "crank"), "run", "--backend", "direct-wasm", str(source)],
                                      capture_output=True, text=True, cwd=ROOT, timeout=120)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertEqual(done.stdout.split(), run(source))


if __name__ == "__main__":
    unittest.main()
