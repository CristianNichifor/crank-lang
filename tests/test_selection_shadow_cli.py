"""A prediction must not change actual test execution or replace user files."""
from contextlib import redirect_stdout, redirect_stderr
import io
import json
from pathlib import Path
import tempfile
import unittest

import crank


class SelectionCLI(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.source = Path(folder.name) / "main.crk"
        self.source.write_bytes(Path(__file__).with_name("pass").joinpath("shift-width.crk").read_bytes())
        self.report = self.source.with_suffix(".json")

    def invoke(self, report, *options):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            status = crank.main(["test", str(self.source), "--json", "--selection-shadow", str(report), *options])
        self.assertEqual(err.getvalue(), "")
        result = json.loads(out.getvalue())
        self.assertEqual(status, 0 if result["ok"] else 1)
        return result

    def test_warm_prediction_still_executes_the_test(self):
        for cold in (True, False):
            result = self.invoke(self.report)
            self.assertTrue(result["ok"], result)
            self.assertIn("PASS shift counts below the operand width", result["output"])
            data = json.loads(self.report.read_text())
            self.assertEqual(len(data["executed"]), 1)
            self.assertEqual(data["selected"], data["executed"] if cold else [])
            self.assertEqual(data["missed_failures"], [])

    def test_transitive_edits_reversal_and_failure_run_both_cases(self):
        leaf = self.source.with_name("leaf.crk")
        self.source.with_name("middle.crk").write_text(
            "import leaf.{seed}\npub fn adjusted() -> i32 { return seed() + 1 }\n")
        self.source.write_text('''import middle.{adjusted}
fn main() {}
test "through middle" { assert(adjusted() <= 3) }
test "independent" { assert(3 == 3) }
''')
        both = ["through middle", "independent"]

        def check(value, selected, reason, *, fails=False):
            leaf.write_text(f"pub fn seed() -> i32 {{ return {value} }}\n")
            result = self.invoke(self.report)
            self.assertEqual(result["ok"], not fails, result)
            self.assertIn("PASS independent", result["output"])
            self.assertIn(("FAIL" if fails else "PASS") + " through middle", result["output"])
            data = json.loads(self.report.read_text())
            self.assertEqual(data["executed"], both)
            self.assertEqual(data["selected"], selected)
            self.assertEqual(data["reason"], reason)
            self.assertEqual(data["failed"], result["failed"])
            self.assertEqual(data["missed_failures"], [])
            return data["tests"]

        original = check(1, both, "cold")
        check(1, [], "compare")
        changed = check(2, both[:1], "compare")
        self.assertNotEqual(changed[0]["digest"], original[0]["digest"])
        self.assertEqual(changed[1]["digest"], original[1]["digest"])
        restored = check(1, both[:1], "compare")
        self.assertEqual(restored[0]["digest"], original[0]["digest"])
        check(4, both[:1], "compare", fails=True)
        check(1, both, "previous-failure")
        check(1, [], "compare")

    def test_task_scope_keeps_its_caller_without_selecting_unrelated_test(self):
        self.source.write_text('''fn double(n: i32) -> i32 { return 2 * n }

fn total() -> task.Error!i32 {
    mut sum = 0
    try task_scope tasks = task.scope(task.sequential(), task.Policy.fail_fast) {
        let a = try spawn tasks, double(2)
        let b = try spawn tasks, double(3)
        sum = try task.join(move a) + try task.join(move b)
    }
    return sum
}

test "task caller" { assert_equal(total() catch -1, 10) }
test "independent" { assert(3 == 3) }
''')
        for _ in range(2):
            result = self.invoke(self.report)
            self.assertTrue(result["ok"], result)
            self.assertIn("PASS task caller", result["output"])
            self.assertIn("PASS independent", result["output"])
        data = json.loads(self.report.read_text())
        self.assertEqual(data["executed"], ["task caller", "independent"])
        self.assertEqual(data["selected"], ["task caller"])
        self.assertIn("task", data["tests"][0]["always"])
        self.assertEqual(data["tests"][1]["reason"], "unchanged")
        self.assertEqual(data["missed_failures"], [])

    def test_escaping_closures_keep_their_callers_for_both_representations(self):
        examples = Path(__file__).resolve().parents[1] / "examples"
        for filename, expected in (("closures-escaping.crk", 23), ("closures-escaping-move.crk", 12)):
            with self.subTest(filename=filename):
                report = self.source.with_name(filename + ".json")
                self.source.write_text((examples / filename).read_text() +
                                       f'\ntest "escaping caller" {{ assert_equal(exercise() catch -1, {expected}) }}\n'
                                       'test "independent" { assert(3 == 3) }\n')
                for _ in range(2):
                    result = self.invoke(report)
                    self.assertTrue(result["ok"], result)
                    self.assertIn("PASS escaping caller", result["output"])
                    self.assertIn("PASS independent", result["output"])
                data = json.loads(report.read_text())
                self.assertEqual(data["executed"], ["escaping caller", "independent"])
                self.assertEqual(data["selected"], ["escaping caller"])
                self.assertIn("closure", data["tests"][0]["always"])
                self.assertEqual(data["tests"][1]["reason"], "unchanged")
                self.assertEqual(data["missed_failures"], [])

    def test_never_replace_a_source_or_unrelated_file(self):
        self.report.write_text('{"keep": 42}')
        for path in (self.source, self.report):
            before = path.read_bytes()
            self.assertFalse(self.invoke(path)["ok"])
            self.assertEqual(path.read_bytes(), before)

    def test_conflicting_modes_do_not_write_a_report(self):
        for options in (["--filter", ""], ["--backend", "all"], ["--docs"], ["--coverage"], ["--native-coverage"]):
            with self.subTest(options=options), self.assertRaises(SystemExit) as stopped:
                self.invoke(self.report, *options)
            self.assertEqual(stopped.exception.code, 2)
            self.assertFalse(self.report.exists())
