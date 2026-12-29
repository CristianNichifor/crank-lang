"""Small project-budget checks without invoking a native compiler."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import crank
from crank_lang.tooling import project_budgets


class ProjectBudgetReportTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.entry = self.root / "main.crk"
        self.entry.write_text("fn main() {}\n")
        self.config = self.root / "crank.toml"

    def check(self, limits, *args):
        self.config.write_text("[budgets]\n" + limits)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = crank.main(["check", str(self.entry), "--budgets", "--json", *args])
        self.assertEqual(err.getvalue(), "")
        result = json.loads(out.getvalue())
        self.assertEqual(status, 0 if result["ok"] else 1)
        return result

    def test_exact_limits_then_all_excesses_including_import(self):
        self.entry.write_text("import helper.{work}\nfn main() { work() }\n")
        (self.root / "helper.crk").write_text(
            'pub fn work() {\n    // } unsafe {\n    print("} unsafe {")\n}\n')
        with patch.object(project_budgets, "_retained", side_effect=AssertionError):
            result = self.check("max-file-lines = 4\nmax-function-lines = 4\nmax-unsafe-blocks = 0")
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["budgets"]["observed"], result["budgets"]["limits"])
            result = self.check("max-file-lines = 3\nmax-function-lines = 3")
            self.assertFalse(result["ok"])
            file, fn = result["budgets"]["violations"]
            self.assertTrue(file["file"].endswith("helper.crk"))
            self.assertEqual((fn["function"], fn["line"], fn["actual"]), ("work", 1, 4))
            self.assertEqual(len(result["diagnostics"]), 2)

    def test_unsafe_in_unused_source_and_test_count_once_each(self):
        source = 'fn unused() { unsafe { } }\ntest "unsafe" { unsafe { } }\n'
        functions, blocks = project_budgets._Spans(source).measure()
        self.assertEqual(functions, [("unused", 1, 1)])
        self.assertEqual(blocks, 2)

    def test_only_project_retained_sites_count(self):
        kept = {(str(self.entry), 1, 8): (), ("external.crk", 2, 1): ()}
        with patch("crank_lang.backends.c.backend.CBackend") as backend, \
                patch("crank_lang.tooling.bounds_report._sites", return_value=(kept, 0, 7)):
            result = self.check("max-retained-checks = 0")
            self.assertFalse(result["ok"])
            self.assertEqual(result["budgets"]["observed"], {"max-retained-checks": 1})
            self.assertTrue(backend.call_args.args[0].include_tests)

    def test_empty_configuration_and_wasm_only_refuse_missing_evidence(self):
        self.assertFalse(self.check("")["ok"])
        with patch.object(project_budgets, "_retained", side_effect=AssertionError):
            result = self.check("max-retained-checks = 0", "--target", "wasm")
            self.assertFalse(result["ok"])
            self.assertIn("requires a native check", str(result["diagnostics"]))

    def test_multi_target_reports_both_sources_and_one_native_measurement(self):
        self.entry.write_text("import helper.{work}\nfn main() { work() }\n")
        (self.root / "helper.native.crk").write_text("pub fn work() {}\n")
        (self.root / "helper.wasm.crk").write_text("pub fn work() {\n}\n")
        with patch.object(project_budgets, "_retained", return_value=0) as retained:
            result = self.check("max-function-lines = 1\nmax-retained-checks = 0")
        retained.assert_called_once()
        self.assertFalse(result["ok"])
        self.assertEqual(result["budgets"]["native"]["violations"], [])
        wasm = result["budgets"]["wasm"]
        self.assertIn("max-retained-checks", wasm["skipped"])
        self.assertEqual(wasm["observed"], {"max-function-lines": 2})

    def test_wasm_entry_cannot_supply_native_evidence(self):
        self.entry = self.root / "main.wasm.crk"
        self.entry.write_text("fn main() {}\n")
        with patch.object(project_budgets, "_retained", side_effect=AssertionError):
            result = self.check("max-retained-checks = 0")
        self.assertFalse(result["ok"])
        self.assertIn("requires a native check", str(result["diagnostics"]))

    def test_native_emitter_retains_dynamic_access_only(self):
        self.entry.write_text("""fn next_byte(source: []u8, at: usize) -> u8 {
    return source[at + 1]
}

fn main() {
    let text = [2]u8 {49, 50}
    print(next_byte(text, 0), text[0])
}
""")
        result = self.check("max-retained-checks = 0", "--target", "native")
        self.assertFalse(result["ok"])
        self.assertEqual(result["budgets"]["observed"], {"max-retained-checks": 1})
