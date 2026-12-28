"""Reporting should preserve the first edit and the order of later samples."""
import unittest

from tools.bench.benchmark_lsp import timing_summary


class EditorSampleTests(unittest.TestCase):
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
