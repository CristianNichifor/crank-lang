"""Reconstruct delay before and after the send from scripted timings only."""
import unittest
from unittest.mock import patch

from tests.test_http_driver_diagnosis import complete
from tests.test_http_reader_schedule import MS, read, window
from tools.bench import server_http_readers as readers
from tools.bench import server_http_shards as shards


class PacedLatency(unittest.TestCase):
    def test_pair_each_delay_with_its_own_reply_and_ignore_skipped_ticks(self):
        # The late send is followed by a fast reply. The on-time send is
        # followed by a slower reply. Their p99 values cannot be added.
        row, samples = read([0, 120 * MS, 130 * MS, 130 * MS, 150 * MS, 250 * MS,
                             300 * MS, 1000 * MS], 2)
        report = {"readers": 1}
        with patch.object(readers.http, "WINDOW_SECONDS", 1):
            readers.summarize(report, [(row, samples)])
        self.assertEqual(report["skipped_ticks"], 18)
        self.assertEqual(report["latency_us"]["p99"], 100_000)
        self.assertEqual(report["send_schedule"]["late_us"]["p99"], 120_000)
        self.assertEqual(report["paced"]["latency_us"]["p99"], 130_000)
        self.assertEqual(report["paced"]["tail_replies"], 1)
        self.assertEqual(report["paced"]["tail_send_delay_longer"], 1)
        self.assertNotIn(readers.RAW_LATE, report["clients"][0])

    def test_tail_ties_across_readers_and_nanosecond_cutoff(self):
        results = [({}, [1000, 1001]), ({}, [501, 500])]
        paced = readers.paced_latency([[0, 0], [500, 501]], results)
        self.assertEqual(paced["latency_us"]["p99"], 1.001)
        self.assertEqual(paced["tail_replies"], 3)
        self.assertEqual(paced["tail_send_delay_longer"], 1)
        self.assertIsNone(readers.paced_latency([[]], [({}, [])]))

    def test_cohorts_require_complete_measurement(self):
        windows = [window(i) for i in (1, 2)]
        key = "median_window_paced_p99_us"
        windows[0]["paced"] = {"latency_us": {"p99": 100}}
        self.assertNotIn(key, readers.cohort_summary(1024, windows, 2))
        windows[1]["paced"] = {"latency_us": {"p99": 300}}
        self.assertEqual(readers.cohort_summary(1024, windows, 2)[key], 200)

    def test_direction_reversal_warns_only_for_usable_pairs(self):
        stages = shards.pair_stages(2, 2)
        for stage in stages:
            single = stage["side"] == "single"
            complete(stage, p99=12 if single else 9)
            stage["windows"][0]["paced"] = {
                "latency_us": {"p99": 14 if single or stage["pair"] == 2 else 20},
                "tail_replies": 8, "tail_send_delay_longer": 6}
        report = shards.aggregate(stages)
        self.assertEqual(report["conclusion"]["direction"], "sharded_lower")
        self.assertEqual(report["conclusion"]["cautions"], ["paced_p99_reversal"])
        self.assertEqual(report["metrics"]["paced_p99_us"]["difference"]["median"], 3)
        self.assertEqual(report["pairs"][0]["single"]["paced_tail_send_delay_longer_share"], 0.75)
        stages[0]["windows"][0]["skipped_ticks"] = 1
        self.assertEqual(shards.aggregate(stages)["conclusion"]["cautions"], [])
        del stages[0]["windows"][0]["paced"]
        report = shards.aggregate(stages)
        self.assertNotIn("paced_p99_us", report["metrics"])
        self.assertNotIn("paced_tail_send_delay_longer_share", report["metrics"])
