"""The shadow report summary counts saved evidence and runs no test."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest

from crank_lang.tooling.selection_shadow import FORMAT, _digest
from tools.bench import selection_shadow_summary as summary


class SelectionSummaryCLI(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def write(self, name, reasons, *, reason="compare", failed=(), missed=(), always=None, **changes):
        rows = [{"index": i, "name": f"t{i}", "dependencies": [], "digest": "d", "reason": why,
                 "always": (always or {}).get(i, [])} for i, why in enumerate(reasons)]
        report = {"format": FORMAT, "entry": "/main.crk", "backend": "interpreter", "context": "c",
                  "mode": "affected" if reason == "compare" else "all", "reason": reason,
                  "selected": [r["name"] for r in rows if r["reason"] != "unchanged"],
                  "executed": [r["name"] for r in rows], "failed": list(failed), "tests": rows,
                  "missed_failures": list(missed), **changes}
        report["report_digest"] = _digest(report)
        path = self.root / name
        path.write_text(json.dumps(report), encoding="utf-8")
        return path

    def invoke(self, *args):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            status = summary.main([str(arg) for arg in args])
        return status, out.getvalue(), err.getvalue()

    def test_counts_misses_and_retained_cases_apart_from_full_runs(self):
        cold = self.write("cold.json", ["cold"] * 4, reason="cold")
        edit = self.write("edit.json", ["changed", "external", "external", "unchanged"],
                          failed=["zero", "three"], missed=["three"], always={1: ["task", "closure"]})
        before = [path.read_bytes() for path in (cold, edit)]
        status, out, err = self.invoke("--json", cold, edit)
        self.assertEqual((status, err), (1, ""))
        data = json.loads(out)
        compared = data["compared"]
        self.assertEqual({key: compared[key] for key in ("reports", *summary.COUNTS)},
                         {"reports": 1, "executed": 4, "retained": 3, "omittable": 1, "failed": 2, "missed": 1,
                          "retained_failures": 1, "retained_passes": 2})
        self.assertEqual(compared["retained_by_reason"], {"changed": 1, "external": 2})
        self.assertEqual(compared["external_causes"], {"closure": 1, "previous-snapshot": 1, "task": 1})
        self.assertEqual((data["all"]["executed"], data["all"]["retained"]), (8, 7))
        self.assertEqual([row["path"] for row in data["reports"]], [str(cold), str(edit)])
        self.assertEqual([path.read_bytes() for path in (cold, edit)], before)
        status, out, _ = self.invoke(cold, edit)
        self.assertEqual(status, 1)
        self.assertIn("Missed 1 of 2 failures in compared runs.", out)
        self.assertIn(f'MISSED {json.dumps(str(edit))}: "three"', out)

    def test_absence_of_failures_is_not_reported_as_evidence(self):
        # A failure in a full run says nothing about the comparison.
        first = self.write("first.json", ["cold"], reason="cold", failed=["zero"])
        warm = self.write("warm.json", ["unchanged"])
        again = self.write("again.json", ["unchanged"])
        status, out, _ = self.invoke(first, warm, again)
        self.assertEqual(status, 0)
        self.assertIn("Compared runs: 2 of 3.", out)
        self.assertIn("no evidence about misses", out)

    def test_unattributed_failure_in_a_full_run_is_still_a_miss(self):
        path = self.write("full.json", ["context"], reason="context", failed=["unknown"], missed=["unknown"])
        status, out, _ = self.invoke(path)
        self.assertEqual(status, 1)
        self.assertIn('"unknown"', out)

    def test_rejects_damaged_inconsistent_and_repeated_reports(self):
        good = self.write("good.json", ["unchanged"])
        tampered = self.root / "tampered.json"
        tampered.write_text(good.read_text().replace("/main.crk", "/other.crk"))
        text = self.root / "text.json"
        text.write_bytes(b"\xff")
        bad = [tampered, text, self.root / "missing.json", self.root,
               self.write("skipped.json", ["changed", "unchanged"], executed=["t0"]),
               self.write("selected.json", ["unchanged"], selected=["t0"]),
               self.write("mode.json", ["unchanged"], mode="all"),
               self.write("reason.json", ["changed"], reason="cold"),
               self.write("hidden.json", ["unchanged"], failed=["zero"]),
               self.write("extra.json", ["changed"], missed=["zero"]),
               good]
        for path in bad:
            with self.subTest(path=path.name):
                status, out, err = self.invoke(good, path)
                self.assertEqual((status, out), (2, ""))
                self.assertIn("selection report", err)


if __name__ == "__main__":
    unittest.main()
