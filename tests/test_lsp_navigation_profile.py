"""Exercise the navigation timing breakdown on a small in-process workspace."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.lsp_store import NeedsWhole
from tools.bench.profile_lsp_navigation import (
    combined_ms, comparison_markdown, markdown, profile_project, verify_locations, verify_reuse,
)


class NavigationProfileTests(unittest.TestCase):
    def test_normalizing_a_crlf_dependency_rechecks_the_importer(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve()
            (workspace / "main.crk").write_bytes(
                b'import "project:worker"\nfn main() { print(worker.value()) }\n')
            (workspace / "worker.crk").write_bytes(
                b"module worker\r\n\r\npub fn value() -> i32 { return 7 }\r\n")
            report = profile_project(workspace, "worker.crk", "worker.value(", repeated_edits=0,
                                     unchanged_samples=1)
        opened = report["notifications"]["open dependency"]
        self.assertEqual(opened["discoveries"], 2)
        self.assertEqual(opened["whole_checks"], 2)
        self.assertEqual(opened["diagnostic_rechecks"], {})

    def test_profiles_open_and_moving_edits(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory).resolve()
            (workspace / "main.crk").write_text(
                "import \"project:worker\"\nfn main() { print(worker.value()) }\n")
            # This trial opens a byte-identical dependency. read_text() normalizes
            # CRLF in the editor while discovery retains the on-disk digest.
            (workspace / "worker.crk").write_bytes(b"module worker\n\npub fn value() -> i32 { return 7 }\n")
            (workspace / "extra.crk").write_text(
                "import \"project:worker\"\nfn extra() -> i32 { return worker.value() }\n")
            nested = workspace / "nested"
            nested.mkdir()
            (nested / "unrelated.crk").write_text("fn value() -> i32 { return 11 }\n")
            report = profile_project(workspace, "worker.crk", "worker.value(", repeated_edits=2, recovery=True)

            with patch("crank_lang.tooling.lsp_index.IndexStore.index", side_effect=NeedsWhole):
                fallback = profile_project(workspace, "worker.crk", "worker.value(", repeated_edits=0)

        self.assertNotIn("repair", fallback)
        notices = report["notifications"]
        self.assertEqual(list(notices), ["open main", "open dependency", "missing", "repair"])
        self.assertEqual(notices["open main"]["whole_checks"], 1)
        self.assertEqual(notices["open main"]["discoveries"], 1)
        self.assertGreater(notices["open main"]["discovery_ms"], 0)
        self.assertGreater(notices["open dependency"]["discoveries"], notices["open dependency"]["whole_checks"])
        for notice in notices.values():
            self.assertGreaterEqual(notice["total_ms"], notice["whole_check_ms"] + notice["discovery_ms"])
            self.assertGreaterEqual(notice["analyses"], notice["whole_checks"])
        self.assertTrue(notices["missing"]["diagnostics"])
        self.assertEqual(notices["repair"]["diagnostics"], [])
        for request in ("definition", "references"):
            self.assertEqual(report["missing"][request]["locations"], [])
            self.assertEqual(report["repair"][request]["locations"], report["unchanged"][request]["locations"])

        first = fallback["first_valid_edit"]["references"]
        self.assertEqual(first["locations"], report["first_valid_edit"]["references"]["locations"])
        self.assertEqual(first["workspace_entries"]["extra.crk"]["calls"], 1)
        self.assertEqual(first["module_analysis"]["answers"], 0)
        self.assertGreater(first["module_analysis"]["phase_ms"]["index"], 0)
        self.assertAlmostEqual(first["total_ms"], first["module_analysis"]["ms"] + first["workspace_scan_ms"]
                               + first["lookup_ms"] + sum(scope["ms"] for scope in first["analysis"].values()))

        self.assertNotIn(str(workspace), json.dumps(report))
        self.assertEqual(set(report["open"]["references"]["workspace_entries"]),
                         {"nested/unrelated.crk"})
        self.assertEqual(report["open"]["definition"]["discoveries"], 0)
        first_scan = report["open"]["references"]
        # Both candidates spell value, but only extra.crk imports worker.
        self.assertEqual(first_scan["discoveries"], 1)
        self.assertEqual(first_scan["whole_checks"], 0)
        self.assertGreater(first_scan["discovery_ms"], 0)
        self.assertGreaterEqual(first_scan["analysis"]["workspace"]["ms"],
                                first_scan["discovery_ms"] + first_scan["whole_check_ms"])
        self.assertEqual(report["unchanged"]["references"]["discoveries"], 0)
        self.assertEqual(len(report["repeated_valid_edits"]), 2)
        first_edit, *later = report["edit_notifications"]
        self.assertEqual(len(later), 2)
        for notice in [first_edit, *later]:
            counts = notice["diagnostic_rechecks"]
            self.assertEqual(set(counts), {"main.crk", "worker.crk"})
            self.assertGreaterEqual(counts["main.crk"], 1)
            self.assertGreaterEqual(counts["worker.crk"], 1)
        self.assertGreater(first_edit["parse_reuse"]["store_hits"], 0)
        # The already navigated open importer can provide definition spans
        # directly from its first check. The edited module still indexes lazily.
        definition = report["first_valid_edit"]["definition"]
        self.assertEqual(definition["parse_reuse"]["store_hits"], 0)
        self.assertEqual(definition["index_rechecks"], 0)
        self.assertEqual(definition["whole_checks"], 0)
        self.assertGreater(report["first_valid_edit"]["references"]["index_rechecks"], 0)
        self.assertGreater(report["first_valid_edit"]["references"]["index_recheck_ms"], 0)
        self.assertGreater(report["first_valid_edit"]["references"]["parse_reuse"]["store_hits"], 0)
        self.assertGreater(later[0]["parse_reuse"]["store_misses"], 0)
        unchanged = [report["unchanged"], *report["repeated_unchanged"]]
        self.assertEqual(len(unchanged), 5)
        for request, summary in report["unchanged_summary"].items():
            for key, stats in summary.items():
                timings = [sample[request] for sample in unchanged]
                values = sorted(row["module_analysis"]["ms"] if key == "module_ms" else row[key] for row in timings)
                self.assertEqual(stats, {"min": values[0], "median": values[2], "max": values[4]})
        for stage in (report["open"], report["first_valid_edit"], *report["repeated_valid_edits"], *unchanged):
            self.assertEqual(set(stage), {"definition", "references"})
            definition = stage["definition"]
            self.assertEqual(definition["analysis"]["workspace"], {"calls": 0, "ms": 0})
            self.assertEqual(definition["workspace_scan_ms"], 0)
            self.assertEqual(definition["workspace_entries"], {})
            self.assertEqual([site["path"] for site in definition["locations"]], ["worker.crk"])
            references = stage["references"]
            self.assertEqual([site["path"] for site in references["locations"]],
                             ["extra.crk", "main.crk", "worker.crk"])
            self.assertIn(definition["locations"][0], references["locations"])
            entries = references["workspace_entries"]
            self.assertNotIn("extra.crk", entries)
            module = references["module_analysis"]
            self.assertEqual(module["answers"], 1)
            self.assertEqual(module["attempts"], 1)
            self.assertEqual(module["retained"], ["extra.crk"])
            self.assertEqual(module["reused"], int(stage is not report["open"]))
            for name in ("setup", "check", "index"):
                self.assertGreater(module["phase_ms"][name], 0)
            aggregate = references["analysis"]["workspace"]
            self.assertEqual(aggregate["calls"], sum(entry["calls"] for entry in entries.values()))
            self.assertAlmostEqual(aggregate["ms"], sum(entry["ms"] for entry in entries.values()))
            for timing in stage.values():
                module = timing["module_analysis"]
                phases = module["phase_ms"]
                self.assertEqual(set(phases), {"setup", "check", "index", "other"})
                self.assertTrue(all(time >= 0 for time in phases.values()))
                self.assertAlmostEqual(module["ms"], sum(phases.values()))
                times = [timing["workspace_scan_ms"], timing["lookup_ms"], timing["module_analysis"]["ms"],
                         *(scope["ms"] for scope in timing["analysis"].values())]
                self.assertTrue(all(time >= 0 for time in times))
                self.assertAlmostEqual(timing["total_ms"], sum(times))

        def rechecked(stage):
            return stage["references"]["module_analysis"]["rechecked"]

        self.assertGreater(rechecked(report["open"]), 0)
        self.assertEqual(rechecked(report["first_valid_edit"]), rechecked(report["repeated_valid_edits"][0]))
        self.assertGreater(rechecked(report["repeated_valid_edits"][0]), 0)
        for sample in unchanged:
            self.assertEqual(rechecked(sample), 0)
            for request in sample:
                self.assertEqual(sample[request]["locations"], report["repeated_valid_edits"][-1][request]["locations"])
        table = markdown({"toy": report})
        self.assertIn("Module answers / attempts / reused / ms", table)
        self.assertIn("Syntax hits / misses", table)
        self.assertIn("Diagnostic modules by entry", table)
        self.assertIn(f"`main.crk` ({first_edit['diagnostic_rechecks']['main.crk']})", table)
        self.assertIn("Index rechecks / ms", table)
        self.assertIn(f"| toy | 1 | {first_edit['total_ms']:.3f} |", table)
        self.assertIn("| toy | open dependency |", table)
        self.assertIn("| toy | first definition |", table)
        self.assertIn("| toy | first references |", table)
        self.assertIn("Discoveries / ms", table)
        self.assertIn("| toy | Missing import | definition |", table)
        self.assertIn("| toy | Repair | references |", table)
        self.assertIn("| toy | First valid edit | references |", table)
        self.assertIn("| toy | references | 5 |", table)
        self.assertIn("| toy | definition | 5 |", table)
        self.assertIn("| toy | Later valid edit 2 | definition |", table)
        self.assertIn("`extra.crk` (1 / ", markdown({"toy": fallback}))
        self.assertIn("`nested/unrelated.crk` (1 / ", table)
        self.assertNotIn(str(workspace), table)

        baseline = json.loads(json.dumps(report))
        baseline["open"]["definition"]["total_ms"] += 1
        verify_locations({"toy": report}, {"toy": baseline})
        baseline["repeated_valid_edits"][-1]["references"]["locations"][0]["range"]["start"]["line"] += 1
        with self.assertRaisesRegex(ValueError, "toy edit 3: references"):
            verify_locations({"toy": report}, {"toy": baseline})

        baseline = json.loads(json.dumps(report))
        baseline["repeated_unchanged"][-1]["references"]["locations"].pop()
        with self.assertRaisesRegex(ValueError, "toy unchanged 5: references"):
            verify_locations({"toy": report}, {"toy": baseline})

        baseline = json.loads(json.dumps(report))
        baseline["notifications"]["missing"]["diagnostics"].clear()
        with self.assertRaisesRegex(ValueError, "toy missing: diagnostics"):
            verify_locations({"toy": report}, {"toy": baseline})
        baseline = json.loads(json.dumps(report))
        baseline["repair"]["references"]["locations"].pop()
        with self.assertRaisesRegex(ValueError, "toy repair: references"):
            verify_locations({"toy": report}, {"toy": baseline})


class NavigationComparisonTests(unittest.TestCase):
    def test_candidate_reuse_only_and_combined_times(self):
        def sample(reused):
            return {"definition": {"total_ms": 1, "locations": []},
                    "references": {"total_ms": 2, "locations": [{"path": "checks.crk"}],
                                   "workspace_entries": {},
                                   "module_analysis": {"retained": ["checks.crk"], "reused": reused,
                                                       "answers": 1, "attempts": 1, "rechecked": 0}}}

        project = {"notifications": {"open main": {"total_ms": 5}, "open dependency": {"total_ms": 6}},
                   "open": sample(0), "first_valid_edit": sample(1), "repeated_valid_edits": [sample(1)],
                   "edit_notifications": [{"total_ms": 7}, {"total_ms": 8}],
                   "unchanged": sample(1), "repeated_unchanged": [sample(1)]}
        candidate = {"kv": project}
        base = json.loads(json.dumps(candidate))
        base["kv"]["open"]["references"]["module_analysis"].update(retained=[], answers=0)
        base["kv"]["first_valid_edit"]["references"]["module_analysis"]["reused"] = 0
        base["kv"]["open"]["definition"]["total_ms"] += 2
        verify_locations(candidate, base)
        verify_reuse(candidate)
        self.assertEqual(combined_ms(project), {"open": 14, "open_plus_first_edit": 24, "open_plus_all_edits": 35})
        base["kv"]["edit_notifications"][0]["diagnostic_rechecks"] = {"main.crk": 6, "worker.crk": 0}
        project["edit_notifications"][0]["diagnostic_rechecks"] = {"main.crk": 2}
        table = comparison_markdown(base, candidate)
        self.assertIn("| kv | open plus all edits | 37.000 | 35.000 | -2.000 |", table)
        self.assertIn("| kv | `main.crk` | 6 | 2 |", table)
        self.assertIn("| kv | `worker.crk` | 0 | — |", table)
        with self.assertRaisesRegex(ValueError, "kv open"):
            verify_reuse(base)
        for field, value in (("retained", ["checks.crk", "other.crk"]), ("answers", 0), ("reused", 0),
                             ("rechecked", 1), ("attempts", 2)):
            with self.subTest(field=field):
                changed = json.loads(json.dumps(project))
                changed["repeated_unchanged"][0]["references"]["module_analysis"][field] = value
                with self.assertRaisesRegex(ValueError, "kv unchanged 2"):
                    verify_reuse({"kv": changed})
        project["first_valid_edit"]["references"]["workspace_entries"]["checks.crk"] = {"calls": 1}
        with self.assertRaisesRegex(ValueError, "kv edit 1"):
            verify_reuse(candidate)
