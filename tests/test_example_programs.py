"""The refused programs of examples/invalid and the output of three examples that no other test runs."""
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INVALID = ROOT / "examples" / "invalid"


def crank(*args, text=b""):
    return subprocess.run([sys.executable, str(ROOT / "crank.py"), *args], input=text, capture_output=True,
                          cwd=ROOT, timeout=120)


class ExampleProgramTests(unittest.TestCase):
    def test_each_invalid_example_is_refused_with_its_code(self):
        files = sorted(INVALID.glob("*.crk"))
        self.assertTrue(files)
        for file in files:
            with self.subTest(file=file.name):
                expected = re.match(r"// expect: (E\d+)", file.read_text(encoding="utf-8"))
                self.assertTrue(expected, "the first line names no code")
                result = crank("check", str(file))
                self.assertEqual(result.returncode, 1)
                codes = re.findall(rb"error\[(E\d+)\]", result.stdout + result.stderr)
                self.assertEqual(codes[:1], [expected[1].encode()], result.stderr)

    def test_example_output(self):
        cases = (("error-context", b"", b"2:3: bad character (byte 120)"),
                 ("json-lines-stream", b"[18,21,24]\r\n\n[]\n[20,19]", b"3"),
                 ("utf8-count", "aß€😀\n".encode(), b"5"))
        for name, text, expected in cases:
            with self.subTest(name=name):
                result = crank("run", str(ROOT / "examples" / f"{name}.crk"), text=text)
                self.assertEqual((result.returncode, result.stdout.splitlines()), (0, [expected]), result.stderr)


if __name__ == "__main__":
    unittest.main()
