"""Profiling generated sort callbacks preserves fresh checking on every edit."""
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from crank_lang.frontend import closures, frontend
from crank_lang.incremental import program_join
from crank_lang.incremental.module_store import ModuleStore
from tools.bench.benchmark_private_edits import _profile_bodies
from tools.profiling import sort_by_trace


ROOT = Path(frontend.__file__).resolve().parents[2]
SOURCE = """import "core:sort_by"
type Row { start: usize }
fn order(rows: mut []Row, names: [8]u8) {
    sort_by.unstable(Row, mut rows, fn [ref names](a, b) { return names[a.start] < names[b.start] })
}
fn main() {}
"""


class SortByTraceTests(unittest.TestCase):
    def test_edit_and_undo_check_every_callback(self):
        pair = {}
        with TemporaryDirectory() as folder:
            entry = Path(folder).resolve() / "main.crk"
            store = program_join.keep(ModuleStore(entry))
            entry.write_text(SOURCE)
            program_join.check_program(store)
            for direction, text in (("new", SOURCE.replace(" < ", " > ")), ("old", SOURCE)):
                entry.write_text(text)
                events = pair[direction] = []
                with _profile_bodies(entry.parent, ROOT, sort_checks=events) as modules:
                    self.assertFalse(program_join.check_program(store).diagnostics)
                program_join.verify(store)
                stage = modules["<compiler>/core/sort_by.crk"]["source"]
                counts = Counter(e["operation"] for e in events)
                self.assertGreater(counts["body"], 1)
                self.assertEqual(counts["body"], stage["closure_checks"])
                self.assertEqual(sum(e["cpu_ns"] for e in events if e["operation"] == "body"),
                                 stage["closure_cpu_ns"])
                self.assertEqual(counts["clone"], counts["body"])
                self.assertGreaterEqual(counts["snapshot"], counts["clone"])
                self.assertTrue(all(e["cpu_ns"] >= 0 for e in events))
                bodies = [e for e in events if e["operation"] == "body"]
                self.assertTrue(all("loan_walks" in row for row in bodies))
                quick = next(row["loan_walks"] for row in bodies if "quick_sort" in row["function"])
                self.assertGreater(quick["mentioned_roots"], 0)
                self.assertGreater(quick["shared_roots"], 0)
                requests = Counter()
                for row in bodies: requests.update(row["loan_walks"])
                self.assertLess(requests["shared_roots"], requests["mentioned_roots"])
                self.assertEqual(requests["report_order"], 0)
                generated = [e["function"] for e in bodies]
                self.assertTrue(any("quick_sort" in name for name in generated))
                self.assertCountEqual([e["function"] for e in events if e["operation"] == "instantiate"], generated)
                self.assertTrue(any(e.get("reused_body_walk") for e in events))
        run = {"sort_by_trace": pair}
        report = {"projects": {"kv": {"candidate": [run]}}}
        lines = sort_by_trace.describe(report)
        self.assertTrue(any("| candidate | 1 | edit |" in line for line in lines))
        self.assertTrue(any("| candidate | 1 | undo |" in line for line in lines))
        self.assertTrue(any("Shared / mentioned / order" in line for line in lines))
        self.assertFalse(any("n/a" in line for line in lines))

    def test_legacy_reports_and_unrelated_templates(self):
        self.assertEqual(sort_by_trace.describe({"projects": {"kv": {"candidate": [{}]}}}), [])
        legacy = {"sort_by_trace": {"new": [{"operation": "body", "function": "old", "cpu_ns": 10}]}}
        self.assertTrue(any("n/a" in line for line in sort_by_trace.describe(
            {"projects": {"kv": {"candidate": [legacy]}}})))
        original = closures.clone_ast
        original_roots = frontend.Checker.shared_roots
        events = []
        with self.assertRaisesRegex(RuntimeError, "interrupt"), sort_by_trace.observe(events, ROOT):
            fn = frontend.Parser("fn f() {}", file=str(ROOT / "core" / "other.crk")).program().children[0]
            self.assertEqual(closures.clone_ast(fn), fn)
            raise RuntimeError("interrupt")
        self.assertIs(closures.clone_ast, original)
        self.assertIs(frontend.Checker.shared_roots, original_roots)
        self.assertEqual(events, [])
