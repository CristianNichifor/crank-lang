"""core:math: its tables, its fixed table against a reference, its errors, and builds without traps."""
from decimal import Decimal
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

from native_fixture import temporary_library
from tools.checks import math_accuracy as accuracy

ROOT = Path(__file__).resolve().parents[1]
ROW = re.compile(r"op: Op\.(\w+), x: (\w+), y: (\w+), want: (\w+)")


def number(text):
    return struct.unpack("<d", struct.pack("<Q", int(text, 0)))[0]


class CoreMathTests(unittest.TestCase):
    def test_generated_tables_are_current(self):
        result = subprocess.run([sys.executable, str(ROOT / "tools/gen_math_tables.py"), "--check"], timeout=60)
        self.assertEqual(result.returncode, 0, "run tools/gen_math_tables.py")

    def test_fixed_table_agrees_with_the_reference(self):
        rows = ROW.findall((ROOT / "tests/pass/math.crk").read_text(encoding="utf-8"))
        self.assertEqual({name.lower() for name, *_ in rows}, set(accuracy.REFERENCE))
        for name, x, y, want in rows:
            values = [number(x), number(y)][:2 if name.lower() in accuracy.TWO_ARGUMENTS else 1]
            exact = accuracy.REFERENCE[name.lower()](*map(Decimal, values))
            with self.subTest(function=name, arguments=values):
                self.assertLess(accuracy.error(number(want), exact), 0.52)

    @unittest.skipUnless(shutil.which("clang"), "requires Clang")
    def test_random_arguments_without_traps(self):
        with tempfile.TemporaryDirectory() as folder:
            # --no-trap refuses every operation that is not proven to be safe.
            path = accuracy.build(folder, "--no-trap")
            with temporary_library(path) as library:
                functions = accuracy.functions_of(library)
                for name in accuracy.REFERENCE:
                    worst, where, _ = accuracy.measure(name, functions[name], 150, 3)
                    with self.subTest(function=name, arguments=where):
                        self.assertLess(worst, 0.52)


if __name__ == "__main__":
    unittest.main()
