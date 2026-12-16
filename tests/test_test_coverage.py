"""crank test --coverage: statement lines of user modules that the interpreter ran."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.tooling.coverage import ranges

MAIN = "tests/fixtures/coverage/main.crk"
MATCH = "tests/fixtures/coverage/match.crk"
ARMS = "tests/fixtures/coverage/arms.crk"
LOOPS = "tests/fixtures/coverage/loops.crk"
ERRORS = "tests/fixtures/coverage/errors.crk"
HELPER = "tests/fixtures/coverage/helper.crk"


def crank_test(*args, file=MAIN):
    run = subprocess.run([sys.executable, ROOT / "crank", "test", file, *args], cwd=ROOT, capture_output=True, text=True, timeout=120)
    return run.returncode, run.stdout, run.stderr


class CoverageTests(unittest.TestCase):
    def test_summary_and_files_name_the_lines_that_did_not_run(self):
        status, out, _ = crank_test("--coverage")
        self.assertEqual(status, 0)
        self.assertEqual(out.splitlines(), [
            "PASS passing grade",
            "1/1 tests passed",
            "coverage: 6/10 lines (60.0%), branches: 2/4",
            # The else branch and main; then the negative branch and a function that no test calls.
            f"  {MAIN}: 4/6 (66.7%); not run: 7, 12; branches: 1/2; not taken: 4 else",
            f"  {HELPER}: 2/4 (50.0%); not run: 5, 11; branches: 1/2; not taken: 4 then",
        ])

    def test_a_defer_line_counts_and_an_arm_is_a_branch(self):
        status, out, _ = crank_test("--coverage", file=MATCH)
        self.assertEqual(status, 0)
        # Line 4 is the defer; the arm on line 10 is tested by no call, so its line did not run either.
        self.assertEqual(out.splitlines()[-2:], [
            "coverage: 7/10 lines (70.0%), branches: 2/3",
            f"  {MATCH}: 7/10 (70.0%); not run: 10-11, 17; branches: 2/3; not taken: 10 arm",
        ])

    def test_every_arm_is_named_by_its_own_line(self):
        status, out, _ = crank_test("--coverage", file=ARMS)
        self.assertEqual(status, 0)
        # Wildcards (7, 25), a last enum arm (16) and the last arm of a covering bool match (33) have
        # no test of their own; integer, range and bool arms are branches as enum arms are.
        self.assertEqual(out.splitlines()[-2:], [
            "coverage: 14/23 lines (60.9%), branches: 5/12",
            f"  {ARMS}: 14/23 (60.9%); not run: 6-7, 13, 15-17, 25, 33, 38; branches: 5/12; "
            "not taken: 6 arm, 7 arm, 13 arm, 15 arm, 16 arm, 25 arm, 33 arm",
        ])

    def test_loops_and_short_circuits_have_two_sides(self):
        status, out, _ = crank_test("--coverage", file=LOOPS)
        self.assertEqual(status, 0)
        # The for on line 13 never ran without an item and the one on line 16 never ran with one;
        # while true (line 23) has no exit side; a was false, so and stopped short and or went on.
        self.assertEqual(out.splitlines()[-2:], [
            "coverage: 18/21 lines (85.7%), branches: 7/11",
            f"  {LOOPS}: 18/21 (85.7%); not run: 17, 26, 34; branches: 7/11; "
            "not taken: 13 skip, 16 loop, 30 and@14 right, 30 or@20 short",
        ])

    def test_try_and_catch_have_an_error_side_and_a_value_side(self):
        status, out, _ = crank_test("--coverage", file=ERRORS)
        self.assertEqual(status, 0)
        # No try met an error; the fallback on line 15 always ran and the others never did,
        # the handler block of catch |e| on line 23 included.
        self.assertEqual(out.splitlines()[-2:], [
            "coverage: 13/15 lines (86.7%), branches: 8/14",
            f"  {ERRORS}: 13/15 (86.7%); not run: 24, 30; branches: 8/14; not taken: 9 try@17 error, "
            "10 try@18 error, 15 catch@25 value, 19 catch@25 error, 23 catch@30 error, 34 catch@25 error",
        ])

    def test_json_carries_the_report(self):
        status, out, _ = crank_test("--coverage", "--json")
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(out)["coverage"], {
            "lines": 10, "covered": 6, "percent": 60.0, "branches": 4, "branches_taken": 2,
            "files": [{"file": MAIN, "lines": 6, "covered": 4, "percent": 66.7, "missed": [7, 12],
                       "branches": 2, "branches_taken": 1, "untaken": [{"line": 4, "side": "else"}]},
                      {"file": HELPER, "lines": 4, "covered": 2, "percent": 50.0, "missed": [5, 11],
                       "branches": 2, "branches_taken": 1, "untaken": [{"line": 4, "side": "then"}]}]})

    def test_without_the_flag_there_is_no_report(self):
        _, out, _ = crank_test("--json")
        self.assertNotIn("coverage", json.loads(out))

    def test_compiled_backends_refuse(self):
        status, _, err = crank_test("--coverage", "--backend", "native")
        self.assertEqual((status, err.strip()), (1, "error: --coverage requires --backend interpreter or all"))

    @unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "Clang and Node required")
    def test_all_backends_report_the_interpreter_pass(self):
        status, out, _ = crank_test("--coverage", "--backend", "all")
        self.assertEqual(status, 0)
        self.assertEqual(sum(line.startswith("coverage: ") for line in out.splitlines()), 1)
        self.assertIn("coverage: 6/10 lines (60.0%)", out)

    @unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "Clang and Node required")
    def test_all_backends_json_carries_the_report_and_every_backend(self):
        status, out, _ = crank_test("--coverage", "--backend", "all", "--json")
        result = json.loads(out)
        self.assertEqual((status, result["ok"], result["failed"]), (0, True, []))
        self.assertEqual((result["coverage"]["covered"], result["coverage"]["lines"]), (6, 10))
        self.assertTrue(any("native" in line for line in result["output"]), result["output"])

    def test_ranges_join_runs(self):
        self.assertEqual(ranges([3, 4, 5, 9]), "3-5, 9")


if __name__ == "__main__":
    unittest.main()
