"""Opt-in native bounds explanations extend the version 1 checks without changing them."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from crank_lang.tooling.bounds_report import _shown
import test_bounds_report as legacy
from test_bounds_report import SOURCE, VIEWS

ROOT = Path(__file__).resolve().parents[1]
VIEWS_MAIN = legacy.BoundsReportTests.VIEWS_MAIN


class ExplainBoundsTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def run_report(self, source, command="--explain-checks", *, text=False):
        (self.folder / "prog.crk").write_text(source)
        args = [sys.executable, ROOT / "crank.py", command, "prog.crk"]
        if not text:
            args.append("--json")
        return subprocess.run(args, cwd=self.folder, capture_output=True, text=True, timeout=60)

    def report(self, source, command="--explain-checks"):
        run = self.run_report(source, command)
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    def test_expanded_report_preserves_the_original_checks(self):
        old = self.report(SOURCE, "bounds")
        report = self.report(SOURCE)
        self.assertEqual((report["schema"], report["version"]), ("crank.bounds_checks", 2))
        self.assertEqual(old["version"], 1)
        self.assertEqual((report["kept"], report["emitted"], report["proven"]), (2, 2, 2))
        rows = report["checks"]
        self.assertEqual([row["reason_id"] for row in rows], ["view_guard", "array_guard"])
        for row, original, expression in zip(rows, old["checks"], ("[at + 1]", "[at]"), strict=True):
            self.assertEqual(set(row) - set(original), {"reason_id", "span", "suggestion"})
            self.assertEqual({key: row[key] for key in original}, original)
            self.assertTrue(row["suggestion"].strip())
            span = row["span"]
            self.assertEqual(span["start"], {"line": row["line"], "column": row["column"]})
            self.assertEqual(span["end"], {"line": row["line"], "column": row["column"] + len(expression)})
            self.assertEqual(SOURCE.splitlines()[row["line"] - 1][row["column"] - 1:span["end"]["column"] - 1],
                             expression)
        text = self.run_report(SOURCE, text=True)
        self.assertEqual(text.returncode, 0, text.stderr)
        for row in rows:
            self.assertIn(f"[{row['reason_id']}] {row['missing']}\n  {row['suggestion']}", text.stdout)

    def test_nested_multiline_index_ignores_comment_brackets(self):
        source = SOURCE.replace("source[at + 1]", "source[ // ]\n        source[at] as usize\n    ]")
        outer, inner, _ = self.report(source)["checks"]
        self.assertEqual(outer["reason_id"], "index_expression")
        self.assertEqual(outer["span"]["end"], {"line": 16, "column": 6})
        self.assertEqual(inner["span"], {"start": {"line": 15, "column": 15},
                                         "end": {"line": 15, "column": 19}})

    def test_mutable_lengths_and_aliases_have_distinct_advice(self):
        first, second, *_ = self.report(VIEWS + VIEWS_MAIN)["checks"]
        self.assertEqual((first["reason_id"], second["reason_id"]), ("view_length", "view_alias"))
        self.assertNotEqual(first["suggestion"], second["suggestion"])

    def test_fault_emits_no_partial_document(self):
        run = self.run_report("fn main() { missing() }\n")
        self.assertEqual((run.returncode, run.stdout), (1, ""))
        self.assertIn("E101", run.stderr)

    def test_cross_drive_path_stays_absolute(self):
        with patch("crank_lang.tooling.bounds_report.os.path.relpath", side_effect=ValueError("different drives")):
            self.assertEqual(_shown(r"D:\project\prog.crk"), r"D:\project\prog.crk")
