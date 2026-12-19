"""A range loop that only counts rounds holds its end as a plain value in C."""
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crank_lang.backends.c.backend import build  # noqa: E402
from crank_lang.backends.c.native_build import host_target  # noqa: E402
from crank_lang.frontend.frontend import compile_source  # noqa: E402

SOURCE = """module tests.range_loop_ends
fn rounds(n: i64) -> i64 {
    mut count: i64 = 0
    for step in 0..n { count += 3 }
    return count
}
fn skipping(n: usize) -> usize {
    mut count: usize = 0
    for step in 2..n {
        count += 1
        if count % 2 == 0 { continue }
        if count > 6 { break }
    }
    return count
}
fn changing(start: i32) -> i32 {
    mut n = start
    mut count = 0
    for step in 0..n { n += 1  count += 1 }
    return count * 100 + n
}
fn reading(n: i64) -> i64 {
    mut sum: i64 = 0
    for i in 0..n { sum += i }
    return sum
}
fn main() {
    for n in [3]i64 {-1, 0, 4} { print(rounds(n), reading(n)) }
    for n in [4]usize {0, 2, 5, 40} { print(skipping(n)) }
    print(changing(-5), changing(3))
}
"""
OUTPUT = "0 0\n0 0\n12 6\n0\n0\n3\n7\n-5 306\n"


class RangeLoopEndTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("clang"), "clang is required")
    def test_only_loops_that_do_not_read_the_index_hold_the_end(self):
        with TemporaryDirectory() as temp:
            build(compile_source(SOURCE)[2], temp, target="native", optimize=True, native_artifact="exe")
            text = (Path(temp) / "module.c").read_text()
            for name, expected in (("rounds", 1), ("skipping", 1), ("changing", 1), ("reading", 0), ("main", 0)):
                with self.subTest(function=name):
                    body = re.search(rf" u_function_{name}_\w+\([^;\n]*\)\n(?:#line.*\n)*\{{.*?\n\}}", text, re.S)
                    self.assertEqual(body[0].count("UNI_LOOP_END("), expected)
            run = subprocess.run([str(Path(temp) / host_target().program_name)], capture_output=True, text=True, timeout=10)
            self.assertEqual((run.returncode, run.stdout), (0, OUTPUT))


if __name__ == "__main__":
    unittest.main()
