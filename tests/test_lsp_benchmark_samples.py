"""Reporting should preserve the first edit and the order of later samples."""
import unittest
from unittest.mock import Mock, call, patch

from tools.bench.benchmark_lsp import open_document, time_project_open, timing_summary


class EditorSampleTests(unittest.TestCase):
    def test_entry_and_import_split_a_single_open_interval(self):
        client = Mock()
        client.diagnostics_for.return_value = []
        entry, imported = open_document("file:///main.crk", ""), open_document("file:///lib.crk", "")
        with patch("tools.bench.benchmark_lsp.time.perf_counter", side_effect=[1, 1.1000004, 1.1250008]):
            result = time_project_open(client, entry, imported)
        self.assertEqual(client.mock_calls, [
            call.notify("textDocument/didOpen", entry), call.diagnostics_for("file:///main.crk"),
            call.notify("textDocument/didOpen", imported), call.diagnostics_for("file:///lib.crk")])
        # The total rounds once, independently of the two displayed intervals.
        self.assertEqual(result, {"open_entry_ms": 100, "open_import_ms": 25, "open_ms": 125.001})

    def test_clean_import_cannot_hide_entry_diagnostics(self):
        client = Mock()
        client.diagnostics_for.side_effect = [[{"message": "unexpected"}], []]
        with self.assertRaisesRegex(AssertionError, "unexpected open diagnostics"):
            time_project_open(client, open_document("file:///main.crk", ""), open_document("file:///lib.crk", ""))

    def test_one_round_has_no_later_samples(self):
        report = timing_summary([0.125])
        self.assertEqual(report["first_ms"], 125.0)
        self.assertEqual(report["later"], {"samples": 0, "median_ms": None, "p95_ms": None})

    def test_navigation_keeps_the_cold_sample_out_of_later_percentiles(self):
        report = timing_summary([1.5, 0.03, 0.01, 0.02], series="requests_ms")
        self.assertEqual(report["requests_ms"], [1500.0, 30.0, 10.0, 20.0])
        self.assertEqual(report["p95_ms"], 1500.0)
        self.assertEqual(report["later"], {"samples": 3, "median_ms": 20.0, "p95_ms": 30.0})

    def test_comparison_combines_matching_rounds_before_taking_the_median(self):
        from tools.bench.benchmark_lsp import compare_projects, compare_startup

        project = dict(edited_file="lib.crk", parity="passed", server_exit=0, navigation={})
        for kind in ("valid", "invalid", "repair"):
            project[kind] = {"edits_ms": [500, 10, 20, 90]}
            project["navigation"][kind] = {"requests_ms": [600, 80, 10, 10]}
        report = {"rounds_per_project": 4, "projects": {"app": project}}
        rows = list(compare_projects(report, report))
        self.assertEqual([row[1] for row in rows], ["valid", "invalid", "repair"])
        self.assertEqual(rows[0][2:], ((500, 1100, 90), (500, 1100, 90)))
        project.update(open_ms=140, open_navigation_ms=60)
        # Saving 400 ms on first navigation costs 450 ms on open.
        moved = dict(project, open_navigation_ms=510, navigation=dict(
            project["navigation"], valid={"requests_ms": [200, 80, 10, 10]}))
        candidate = dict(report, projects={"app": moved})
        self.assertEqual(list(compare_startup(report, candidate)), [("app", (200, 1100, 1300), (650, 700, 1350))])
        for change in (dict(server_exit=1), dict(parity="failed"), dict(edited_file="other.crk"),
                       dict(repair={"edits_ms": [1]})):
            with self.subTest(change=change), self.assertRaises(ValueError):
                list(compare_projects(report, dict(report, projects={"app": dict(project, **change)})))
