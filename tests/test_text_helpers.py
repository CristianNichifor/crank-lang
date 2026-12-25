"""core:bytes agrees with byte loops on every backend."""
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FUZZ = ROOT / "tests" / "fixtures" / "text-helpers-fuzz.crk"


class TextHelperTests(unittest.TestCase):
    def check(self, backend, longest, other_step):
        source = FUZZ.read_text(encoding="utf-8")
        for name, value in (("LONGEST: usize", longest), ("OTHER_STEP: usize", other_step)):
            source, count = re.subn(rf"const {name} = \d+", f"const {name} = {value}", source)
            self.assertEqual(count, 1, name)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "helpers.crk"
            path.write_text(source, encoding="utf-8")
            ran = subprocess.run([sys.executable, str(ROOT / "crank.py"), "test", "--backend", backend, "--steps", "20000000", str(path)],
                                 capture_output=True, text=True, encoding="utf-8", timeout=900)
        self.assertEqual(ran.returncode, 0, (ran.stdout + ran.stderr)[-3000:])
        self.assertIn("2/2 tests passed", ran.stdout)

    def test_the_compiled_backends(self):
        for backend in ("native", "wasm", "direct-wasm"):
            with self.subTest(backend=backend): self.check(backend, 70, 1)

    def test_the_interpreter(self):
        self.check("interpreter", 17, 17)


if __name__ == "__main__":
    unittest.main()
