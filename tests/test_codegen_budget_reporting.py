"""Budget collections report every bad directive, failed target and unmeasured target."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from tools.checks import codegen_budgets
from tools.checks.codegen_budgets import (BudgetError, check_fixture, directive_warnings, fixture_budgets, main,
                                          parse_budgets)


HELPER = "fn helper(a: i32) -> i32 { return a }\n"
PROBE = 'export extern "C" fn probe(a: i32) -> i32 { return helper(a) }\n'


class BudgetCollectionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()

    def fixture(self, name, source):
        path = self.folder / name
        path.write_text(source, encoding="utf-8")
        return path

    def cli(self, *arguments):
        output, error = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            status = main([str(argument) for argument in arguments])
        return status, output.getvalue(), error.getvalue()

    def emitter(self, path, names, counts=None):
        function = SimpleNamespace(token=SimpleNamespace(file=str(path)), attrs={})
        emitter = MagicMock()
        emitter.ir.functions = {name: function for name in names}
        emitter.generate.return_value = ("", None)
        emitter.counts = counts or {}
        return emitter

    def test_every_bad_directive_in_a_file_is_reported_with_its_line(self):
        source = ("// codegen: wasm function=f locals<=4\n"
                  "// codegen: native function=helper bounds==0\n"
                  "// codegen: native function=f bounds<4\n"
                  "// codegen: native function=helper bounds<=1\n")
        with self.assertRaises(BudgetError) as raised:
            parse_budgets(source)
        self.assertEqual(str(raised.exception).splitlines(), [
            "line 1: unknown backend wasm",
            "line 3: malformed codegen budget",
            "line 4: duplicate budget for native helper bounds",
        ])
        path = self.fixture("bad.crk", source)
        with self.assertRaises(BudgetError) as raised:
            fixture_budgets(path)
        lines = str(raised.exception).splitlines()
        self.assertEqual(len(lines), 3)
        self.assertTrue(all(line.startswith(f"{path}: line ") for line in lines), lines)

    def test_directive_errors_take_priority_over_an_empty_inventory(self):
        with self.assertRaisesRegex(BudgetError, "^line 1: malformed codegen budget$"):
            parse_budgets("// codegen native function=f bounds==1")
        with self.assertRaisesRegex(BudgetError, "^fixture has no codegen budgets$"):
            parse_budgets(HELPER)

    def test_bad_directives_in_any_fixture_stop_measurement_before_compiling(self):
        good = self.fixture("good.crk", "// codegen: native function=helper bounds==0\n" + HELPER)
        first = self.fixture("first.crk", "// codegen: native function=helper bounds<0\n" + HELPER)
        last = self.fixture("last.crk", HELPER)
        with patch.object(codegen_budgets, "compile_path") as compile_path, \
                patch.object(codegen_budgets, "allocation_counts") as run:
            status, output, error = self.cli(good, first, last, self.folder / "absent.crk")
            compile_path.assert_not_called()
            run.assert_not_called()
        self.assertEqual((status, output), (2, ""))
        lines = error.splitlines()
        self.assertEqual(lines[:2], [f"{first}: line 1: malformed codegen budget",
                                     f"{last}: fixture has no codegen budgets"])
        self.assertEqual(len(lines), 3)
        self.assertIn("absent.crk", lines[2])

    def test_measurement_errors_are_collected_across_fixtures(self):
        paths = [self.fixture(name, "// codegen: native function=helper bounds==0\n" + HELPER)
                 for name in ("a.crk", "b.crk", "c.crk")]
        outcomes = [BudgetError("a.crk: native (hosted, native): boom"), [{"line": 1, "passed": True}],
                    BudgetError("c.crk: native (hosted, native): bang")]
        with patch.object(codegen_budgets, "check_fixture", side_effect=outcomes) as check:
            status, output, error = self.cli(*paths)
        self.assertEqual(check.call_count, 3)
        self.assertEqual((status, output), (2, ""))
        self.assertEqual(error.splitlines(), [str(outcomes[0]), str(outcomes[2])])

    def test_measured_rows_and_exit_codes_are_unchanged(self):
        paths = [self.fixture(name, "// codegen: native function=helper bounds==0\n" + HELPER)
                 for name in ("a.crk", "b.crk")]
        for passed, expected in ((True, 0), (False, 1)):
            rows = [[{"line": 1, "passed": True}], [{"line": 1, "passed": passed}]]
            with self.subTest(passed=passed), patch.object(codegen_budgets, "check_fixture", side_effect=rows):
                status, output, error = self.cli(*paths)
                self.assertEqual((status, error), (expected, ""))
                self.assertEqual(json.loads(output), [
                    {"line": 1, "passed": True, "fixture": str(paths[0])},
                    {"line": 1, "passed": passed, "fixture": str(paths[1])},
                ])

    def test_unresolved_targets_are_listed_for_every_backend(self):
        path = self.fixture("main.crk", "// codegen: native function=missing bounds==0\n"
                                        "// codegen: native function=helper bounds==0\n"
                                        "// codegen: native function=absent bounds==0\n"
                                        "// codegen: direct-wasm function=gone locals<=1\n" + HELPER)
        with patch.object(codegen_budgets, "compile_path", return_value=(None, object(), [], None)), \
                patch.object(codegen_budgets, "NativeBounds", return_value=self.emitter(path, ["helper"])), \
                patch.object(codegen_budgets, "DirectWasmBackend", return_value=self.emitter(path, [])), \
                self.assertRaises(BudgetError) as raised:
            check_fixture(path)
        self.assertEqual(str(raised.exception).splitlines(), [
            f"{path}: native (hosted, native): line 1: function missing has 0 specializations in main.crk, expected one",
            f"{path}: native (hosted, native): line 3: function absent has 0 specializations in main.crk, expected one",
            f"{path}: direct-wasm (hosted, wasm): line 4: function gone has 0 specializations in main.crk, expected one",
        ])

    def test_missing_metrics_are_listed_together_and_publish_no_rows(self):
        path = self.fixture("main.crk", "// codegen: native function=helper bounds==0\n"
                                        "// codegen: native function=probe bounds==0\n"
                                        "// codegen: native function=other bounds==0\n" + HELPER + PROBE)
        emitter = self.emitter(path, ["helper", "probe", "other"], {"probe": 0})
        with patch.object(codegen_budgets, "compile_path", return_value=(None, object(), [], None)), \
                patch.object(codegen_budgets, "NativeBounds", return_value=emitter):
            status, output, error = self.cli(path)
        self.assertEqual((status, output), (2, ""))
        self.assertEqual(error.splitlines(), [
            f"{path}: native (hosted, native): line 1: no bounds metric for emitted function helper",
            f"{path}: native (hosted, native): line 3: no bounds metric for emitted function other",
        ])

    def test_warnings_find_directives_and_targets_that_are_not_measured(self):
        source = ("// codegen: native function=helper bounds==0\n"
                  "// codegen: native function=helpr bounds==0\n"
                  + HELPER.rstrip("\n") + " // codegen: native function=helper bounds==1\n"
                  "/// codegen: direct-wasm function=helper locals<=4\n"
                  'fn main() { print("// codegen: native function=f bounds==1") }\n'
                  "fn quote() -> u8 { return '\"' } //codegen: native function=quote bounds==0\n"
                  "// see the guide on codegen budgets\n")
        budgets = parse_budgets(source)
        self.assertEqual([budget.line for budget in budgets], [1, 2])
        ignored = "ignored codegen directive, write it on its own // comment line"
        self.assertEqual(directive_warnings(source, budgets), [
            (2, "function=helpr has no fn declaration in this fixture"),
            (3, ignored), (4, ignored), (6, ignored),
        ])
        clean = "// codegen: native function=helper bounds==0\n" + HELPER
        self.assertEqual(directive_warnings(clean, parse_budgets(clean)), [])

    def test_comments_and_strings_cannot_declare_a_budget_target(self):
        source = ("// codegen: native function=gone bounds==0\n"
                  "// fn gone() {}\n"
                  'fn main() { print("fn gone() {}") }\n')
        self.assertEqual(directive_warnings(source, parse_budgets(source)),
                         [(1, "function=gone has no fn declaration in this fixture")])

    def test_list_reports_warnings_without_changing_rows_or_status(self):
        clean = self.fixture("clean.crk", "// codegen: native function=helper bounds==0\n" + HELPER)
        typo = self.fixture("typo.crk", "// codegen: native function=helpr bounds==0\n"
                            + HELPER.rstrip("\n") + " // codegen: native function=helper bounds==0\n")
        with patch.object(codegen_budgets, "compile_path") as compile_path:
            status, output, error = self.cli("--list", clean, typo)
            compile_path.assert_not_called()
        self.assertEqual(status, 0)
        self.assertEqual([(row["fixture"], row["line"], row["function"]) for row in json.loads(output)],
                         [(str(clean), 1, "helper"), (str(typo), 1, "helpr")])
        self.assertEqual(error.splitlines(), [
            f"{typo}: line 1: warning: function=helpr has no fn declaration in this fixture",
            f"{typo}: line 2: warning: ignored codegen directive, write it on its own // comment line",
        ])

    def test_list_reports_every_bad_fixture_without_a_partial_inventory(self):
        clean = self.fixture("clean.crk", "// codegen: native function=helper bounds==0\n" + HELPER)
        first = self.fixture("first.crk", "// codegen: wasm function=f locals<=4\n// codegen: native function=f\n")
        last = self.fixture("last.crk", HELPER)
        status, output, error = self.cli("--list", first, clean, last)
        self.assertEqual((status, output), (2, ""))
        self.assertEqual(error.splitlines(), [
            f"{first}: line 1: unknown backend wasm",
            f"{first}: line 2: malformed codegen budget",
            f"{last}: fixture has no codegen budgets",
        ])


if __name__ == "__main__":
    unittest.main()
