"""The in-file tests of core:sort and core:sort_by pass on every backend.

They cover the insertion sort boundary lengths, ordered and equal input, the
bounded repair pass and the number of calls a sort makes to its order.
"""
import re, subprocess, sys, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PASSED = re.compile(r"\b(\d+)/(\d+) tests passed")


def run(path):
    return subprocess.run([sys.executable, ROOT / "crank.py", "test", "--backend", "all", "--steps", "10000000", path],
                          capture_output=True, text=True, timeout=600)


class SortInFileTests(unittest.TestCase):
    def check(self, name, tests):
        ran = run(ROOT / "core" / name)
        self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
        counts = PASSED.findall(ran.stdout)
        self.assertEqual(len(counts), 4, ran.stdout)
        for passed, total in counts:
            self.assertEqual(passed, total)
            self.assertGreaterEqual(int(total), tests)

    def test_sort_boundaries_on_every_backend(self):
        self.check("sort.crk", 4)

    def test_sort_by_calls_and_order_on_every_backend(self):
        self.check("sort_by.crk", 4)


if __name__ == "__main__":
    unittest.main()
