"""crank demo runs every example, and crank play can run each of them too."""
import subprocess
import sys
import unittest
from pathlib import Path

import crank

ROOT = Path(__file__).resolve().parents[1]


class DemoTests(unittest.TestCase):
    def test_every_demonstration_passes(self):
        done = subprocess.run([sys.executable, str(ROOT / "crank"), "demo"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=180)
        failed = [line for line in done.stdout.splitlines() if line.startswith("FAIL")]
        self.assertEqual((done.returncode, failed), (0, []), done.stderr[-3000:])
        for example in (ROOT / "examples").glob("*.crk"): self.assertIn(f"--- {example.name}: run ---", done.stdout)

    def test_examples_get_their_input(self):
        for name, output in (("word-count", "words 4 distinct 4 max 1 squares 4\n"), ("packet-report", "frames 0 bytes 0 tags 0 0 0 digest 1\n")):
            with self.subTest(name=name):
                result = crank.evaluate_example(ROOT / "examples" / f"{name}.crk", "run")
                self.assertEqual((result["diagnostics"], result["stdout"]), ([], output))


if __name__ == "__main__":
    unittest.main()
