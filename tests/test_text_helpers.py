"""core:bytes and core:utf8 agree with byte loops and with Python's decoder on every backend."""
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FUZZ = ROOT / "tests" / "fixtures" / "text-helpers-fuzz.crk"
START = 14695981039346656037
TAILS = [0x8080, 0xBFBF, 0x807F, 0x7F80, 0xC080, 0x80C0]


def mix(digest, value):
    return (digest ^ value) * 1099511628211 % 2**64


def first_character(data):
    """The code point at the start of data, or None, and how many bytes one U+FFFD stands for."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as error:
        if error.start == 0: return None, error.end
        text = data[:error.start].decode("utf-8")
    size = len(text[0].encode("utf-8"))
    return ord(text[0]), size


def characters(lead_step, other_step):
    digest = START
    for lead in range(0, 256, lead_step):
        for second in range(0, 256, other_step):
            for tail in TAILS:
                data = bytes([lead, second]) + tail.to_bytes(2, "big")
                for size in range(1, 5):
                    value, step = first_character(data[:size])
                    digest = mix(digest, step if value is None else (value + 1) * 8 + step)
    return digest


def appended(step):
    digest = START
    for value in range(0, 0x110100, step):
        valid = value < 0x110000 and not 0xD800 <= value < 0xE000
        encoded = (chr(value) if valid else "\ufffd").encode("utf-8")
        for byte in encoded: digest = mix(digest, byte)
        digest = mix(digest, len(encoded))
    return digest


class TextHelperTests(unittest.TestCase):
    def check(self, backend, longest, lead_step, other_step, scalar_step):
        source = FUZZ.read_text(encoding="utf-8")
        for name, value in (("LONGEST: usize", longest), ("LEAD_STEP: usize", lead_step),
                            ("OTHER_STEP: usize", other_step), ("SCALAR_STEP: u32", scalar_step),
                            ("CHARACTERS: u64", characters(lead_step, other_step)), ("APPENDED: u64", appended(scalar_step))):
            source, count = re.subn(rf"const {name} = \d+", f"const {name} = {value}", source)
            self.assertEqual(count, 1, name)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "helpers.crk"
            path.write_text(source, encoding="utf-8")
            ran = subprocess.run([sys.executable, str(ROOT / "crank.py"), "test", "--backend", backend, "--steps", "20000000", str(path)],
                                 capture_output=True, text=True, encoding="utf-8", timeout=900)
        self.assertEqual(ran.returncode, 0, (ran.stdout + ran.stderr)[-3000:])
        self.assertIn("4/4 tests passed", ran.stdout)

    def test_the_compiled_backends(self):
        for backend in ("native", "wasm", "direct-wasm"):
            with self.subTest(backend=backend): self.check(backend, 70, 1, 1, 1)

    def test_the_interpreter(self):
        # 0xc3, 0xe1 and 0xf0 are among the steps of 15, and 0x88 to 0xbb among those of 17.
        self.check("interpreter", 17, 15, 17, 9973)


if __name__ == "__main__":
    unittest.main()
