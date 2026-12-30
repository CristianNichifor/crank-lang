"""Project budgets measure each source text once and skip parses that cannot count anything."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import crank
from crank_lang.tooling import project_budgets


class MeasureOnceTests(unittest.TestCase):
    def setUp(self):
        project_budgets._MEASURED.clear()
        self.addCleanup(project_budgets._MEASURED.clear)
        self.parsed = []
        measure = project_budgets._Spans.measure

        def counted(spans):
            self.parsed.append(spans.t.file)
            return measure(spans)

        patcher = patch.object(project_budgets._Spans, "measure", counted)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_same_text_is_parsed_once_and_a_changed_text_again(self):
        source = "fn one() {\n    unsafe { }\n}\n"
        first = project_budgets._measure("a.crk", source)
        # An equal text that is another object, as a second target view holds it.
        again = project_budgets._measure("a.crk", "".join(["fn one() {\n", "    unsafe { }\n}\n"]))
        self.assertEqual(first, ((("one", 1, 3),), 1))
        self.assertEqual(again, first)
        self.assertEqual(self.parsed, ["a.crk"])
        changed = project_budgets._measure("a.crk", "fn one() {}\nfn two() {\n}\n")
        self.assertEqual(changed, ((("one", 1, 1), ("two", 2, 2)), 0))
        self.assertEqual(self.parsed, ["a.crk", "a.crk"])
        # The same text under another path is another file.
        project_budgets._measure("b.crk", source)
        self.assertEqual(self.parsed, ["a.crk", "a.crk", "b.crk"])

    def test_text_without_either_keyword_is_not_parsed(self):
        self.assertEqual(project_budgets._measure("types.crk", "type Point { x: u32, y: u32 }\n"), ((), 0))
        self.assertEqual(self.parsed, [])

    def test_failed_measurement_is_not_kept(self):
        for _ in range(2):
            with self.assertRaises(ValueError):
                project_budgets._measure("bad.crk", "fn broken( {\n")
        self.assertEqual(self.parsed, ["bad.crk", "bad.crk"])
        self.assertNotIn("bad.crk", project_budgets._MEASURED)

    def test_table_stays_bounded(self):
        with patch.object(project_budgets, "_MEASURED_FILES", 2):
            for name in ("a.crk", "b.crk", "c.crk"):
                project_budgets._measure(name, "fn main() {}\n")
            self.assertEqual(list(project_budgets._MEASURED), ["c.crk"])
            # A file already held is replaced in place.
            project_budgets._measure("c.crk", "fn main() {\n}\n")
            project_budgets._measure("d.crk", "fn main() {}\n")
            self.assertEqual(sorted(project_budgets._MEASURED), ["c.crk", "d.crk"])


class BudgetCheckScanTests(unittest.TestCase):
    def setUp(self):
        project_budgets._MEASURED.clear()
        self.addCleanup(project_budgets._MEASURED.clear)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.entry = self.root / "main.crk"
        self.config = self.root / "crank.toml"

    def check(self, limits):
        self.config.write_text("[budgets]\n" + limits)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = crank.main(["check", str(self.entry), "--budgets", "--json"])
        self.assertEqual(err.getvalue(), "")
        result = json.loads(out.getvalue())
        self.assertEqual(status, 0 if result["ok"] else 1)
        return result

    def test_unsafe_budget_alone_parses_no_file_without_the_keyword(self):
        self.entry.write_text("import helper.{work}\nfn main() { work() }\n")
        (self.root / "helper.crk").write_text("pub fn work() {\n}\n")
        with patch.object(project_budgets, "_Spans", side_effect=AssertionError), \
                patch.object(project_budgets, "_retained", side_effect=AssertionError):
            result = self.check("max-unsafe-blocks = 0")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["budgets"]["observed"], {"max-unsafe-blocks": 0})
        self.assertEqual(project_budgets._MEASURED, {})

    def test_repeated_check_replays_the_same_violations_without_parsing(self):
        self.entry.write_text("import helper.{work}\nfn main() { work() }\n")
        (self.root / "helper.crk").write_text("pub fn work() {\n\n}\n\npub fn spare() {\n}\n")
        first = self.check("max-file-lines = 5\nmax-function-lines = 2")
        self.assertFalse(first["ok"])
        self.assertEqual([(issue["key"], issue["actual"], issue.get("function"), issue.get("line"))
                          for issue in first["budgets"]["violations"]],
                         [("max-file-lines", 6, None, None), ("max-function-lines", 3, "work", 1)])
        self.assertEqual(first["budgets"]["observed"], {"max-file-lines": 6, "max-function-lines": 3})
        with patch.object(project_budgets, "_Spans", side_effect=AssertionError):
            second = self.check("max-file-lines = 5\nmax-function-lines = 2")
        self.assertEqual(second["budgets"], first["budgets"])
        self.assertEqual(second["diagnostics"], first["diagnostics"])

    def test_file_shared_by_two_targets_is_parsed_once(self):
        self.entry.write_text("import helper.{work}\nfn main() { work() }\n")
        (self.root / "helper.native.crk").write_text("pub fn work() {}\n")
        (self.root / "helper.wasm.crk").write_text("pub fn work() {\n}\n")
        parsed = []
        measure = project_budgets._Spans.measure

        def counted(spans):
            parsed.append(Path(spans.t.file).name)
            return measure(spans)

        with patch.object(project_budgets._Spans, "measure", counted):
            result = self.check("max-function-lines = 1")
        self.assertFalse(result["ok"])
        self.assertEqual(result["budgets"]["native"]["observed"], {"max-function-lines": 1})
        self.assertEqual(result["budgets"]["wasm"]["observed"], {"max-function-lines": 2})
        self.assertEqual(sorted(parsed), ["helper.native.crk", "helper.wasm.crk", "main.crk"])


if __name__ == "__main__":
    unittest.main()
