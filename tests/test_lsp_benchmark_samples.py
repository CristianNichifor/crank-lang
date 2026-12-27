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
