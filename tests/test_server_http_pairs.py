"""Repeated reader pairs with scripted sweeps. Never open a socket or start a service."""
from contextlib import nullcontext, redirect_stderr
from io import StringIO
import os
import unittest
from unittest.mock import Mock, patch

from tools.bench import server_http_readers as readers
from tools.bench import server_http_shards as shards


ENV = dict(GITHUB_ACTIONS="true", GITHUB_EVENT_NAME="workflow_dispatch",
           CRANK_SERVICE_RUNNER="github-hosted", CRANK_HTTP_READERS="true")


def complete(stage, p99=10, skipped=0, cpu=100, rss=1000):
    stage.update(status="passed",
                 windows=[{"readers": 1024, "in_window_replies": 81_920 - skipped, "late_replies": 0,
                           "skipped_ticks": skipped,
                           "latency_us": {"p50": 1, "p95": 5, "p99": p99, "p100": 2 * p99}}],
                 cohorts=[{"server": {"cpu_ms": cpu, "max_observed_rss_bytes": rss},
                           "driver": {"cpu_ms": 2000, "max_observed_rss_bytes": 50}}])
    if stage["side"] == "sharded":
        stage["available_cpus"] = 4


class RepeatedPairs(unittest.TestCase):
    def test_order_is_balanced_and_only_uses_the_largest_cohort(self):
        for pairs in (2, 4):
            stages = shards.pair_stages(pairs, 2)
            self.assertEqual([stage["side"] for stage in stages],
                             ["single", "sharded", "sharded", "single"] * (pairs // 2))
            self.assertEqual([stage["pair"] for stage in stages],
                             [pair for pair in range(1, pairs + 1) for _ in range(2)])
            positions = {side: sum(i for i, stage in enumerate(stages) if stage["side"] == side)
                         for side in shards.SIDES}
            self.assertEqual(positions["single"], positions["sharded"])
            for stage in stages:
                self.assertEqual((stage["size"], stage["reader_counts"]), (100_000, (1024,)))
                self.assertEqual(stage.get("shards"), 2 if stage["side"] == "sharded" else None)

    def test_stage_cohorts_override_the_default_list(self):
        for stage, expected in (({}, [64, 256, 1024]), ({"reader_counts": (1024,)}, [1024])):
            with patch.object(readers, "cohort_summary"):
                readers.run_cohorts(stage, Mock(), Mock())
            self.assertEqual([window["readers"] for window in stage["windows"]], expected)

    def test_aggregate_pairs_differences_and_exposes_order_effects(self):
        stages = shards.pair_stages(2, 2)
        complete(stages[0], p99=10, skipped=8, cpu=100, rss=1000)
        complete(stages[1], p99=16, skipped=0, cpu=110, rss=1500)
        complete(stages[2], p99=8, skipped=0, cpu=120, rss=1500)
        complete(stages[3], p99=12, skipped=8192, cpu=100, rss=1000)
        report = shards.aggregate(stages)
        self.assertEqual((report["completed_pairs"], report["balanced_order"]), (2, True))
        self.assertEqual((report["shards"], report["available_cpus"], report["readers"]), (2, 4, 1024))
        self.assertEqual([pair["order"] for pair in report["pairs"]],
                         [["single", "sharded"], ["sharded", "single"]])
        latency = report["metrics"]["latency_p99_us"]
        self.assertEqual(latency["single"], {"minimum": 10, "median": 11, "maximum": 12})
        self.assertEqual(latency["sharded"], {"minimum": 8, "median": 12, "maximum": 16})
        self.assertEqual(latency["difference"], {"minimum": -4, "median": 1, "maximum": 6})
        self.assertEqual((latency["pairs_lower"], latency["pairs_higher"]), (1, 1))
        self.assertEqual(latency["median_difference_by_first"], {"single": 6, "sharded": -4})
        self.assertEqual(report["metrics"]["skipped_ticks"]["pairs_lower"], 2)
        self.assertEqual(report["pairs"][1]["single"]["skipped_share"], 0.1)
        self.assertEqual(report["metrics"]["server_cpu_ms"]["difference"]["median"], 15)
        self.assertEqual(report["metrics"]["server_rss_bytes"]["difference"]["median"], 500)
        self.assertEqual(report["pairs"][0]["single"]["driver_core_share"], 0.5)

    def test_partial_evidence_is_marked_unbalanced(self):
        stages = shards.pair_stages(2, 4)[:2]
        for stage in stages:
            complete(stage)
        report = shards.aggregate(stages)
        self.assertFalse(report["balanced_order"])
        self.assertIsNone(report["metrics"]["latency_p99_us"]["median_difference_by_first"]["sharded"])

    def test_incomplete_or_mismatched_runs_rejected(self):
        def failed(stages):
            stages[1]["status"] = "failed"

        def load(stages):
            stages[1]["windows"][0]["readers"] = 256

        def side(stages):
            stages[1]["side"] = "single"

        def pair(stages):
            stages[1]["pair"] = 2

        def count(stages):
            stages[2]["shards"] = 4

        for fault in (failed, load, side, pair, count):
            stages = shards.pair_stages(2, 2)
            for stage in stages:
                complete(stage)
            fault(stages)
            with self.subTest(fault=fault.__name__), self.assertRaises(AssertionError):
                shards.aggregate(stages)
        with self.assertRaises(ValueError):
            shards.aggregate(stages[:3])

    def drive(self, fail_at=None, error=None):
        """Run through readers.run so the shared deadline is part of the check."""
        report = {"pairs": 2, "stages": shards.pair_stages(2, 2)}
        ran = []

        def finish(stage):
            ran.append(stage["side"])
            # A failed restart is only noticed after the window has passed.
            complete(stage)
            if len(ran) == fail_at:
                raise error

        def single(program, stages, service, save, measure_stage):
            self.assertIs(measure_stage, readers.measure)
            service["idle_closed"] = 99_999
            finish(stages[0])

        with patch.object(readers.capacity, "host_info"), patch.object(readers, "admit") as admit, \
                patch.object(readers.capacity, "timeout", return_value=nullcontext()) as timeout, \
                patch("tests.test_http_service.compile_service") as build, \
                patch.object(shards.occupancy, "sweep", side_effect=single), \
                patch.object(shards, "sweep", side_effect=lambda program, stage, save: finish(stage)):
            try:
                readers.run(report, Mock())
            except type(error) if error else () as exc:
                self.assertIs(exc, error)
        self.assertEqual(admit.call_count, 4)
        build.assert_called_once()
        timeout.assert_called_once_with(600)
        return report, ran

    def test_all_pairs_share_one_build_and_deadline(self):
        report, ran = self.drive()
        self.assertEqual(ran, ["single", "sharded", "sharded", "single"])
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["comparison"]["completed_pairs"], 2)
        self.assertEqual([stage["service"]["idle_closed"] for stage in report["stages"]
                          if stage["side"] == "single"], [99_999] * 2)

    def test_failed_baseline_restart_keeps_only_completed_pairs(self):
        for error, status in ((AssertionError("restart"), "failed"),
                              (shards.capacity.Unavailable("memory"), "unavailable")):
            with self.subTest(status=status):
                report, _ = self.drive(4, error)
                self.assertNotIn("status", report)
                self.assertEqual(report["stages"][3]["status"], status)
                self.assertEqual(report["comparison"]["completed_pairs"], 1)
                self.assertFalse(report["comparison"]["balanced_order"])

    def test_pairs_need_shards_and_leave_other_modes_unchanged(self):
        with patch.dict(os.environ, ENV, clear=True), patch.object(readers.sys, "platform", "linux"), \
                patch.object(readers.capacity, "publish"), redirect_stderr(StringIO()), \
                patch.object(readers, "run") as run:
            for args, stages in (([], 1), (["--shards", "2"], 2)):
                readers.main(["--output", "unused", *args])
                report = run.call_args.args[0]
                self.assertNotIn("pairs", report)
                self.assertEqual(report["reader_counts"], (64, 256, 1024))
                self.assertEqual(len(report["stages"]), stages)
            readers.main(["--output", "unused", "--shards", "4", "--pairs", "4"])
            report = run.call_args.args[0]
            self.assertEqual((report["pairs"], len(report["stages"]), report["reader_counts"]), (4, 8, (1024,)))
            for args in (["--pairs", "2"], ["--shards", "2", "--pairs", "3"],
                         ["--shards", "2", "--pairs", "2", "--windows", "8"]):
                with self.assertRaises(SystemExit):
                    readers.main(["--output", "unused", *args])
            self.assertEqual(run.call_count, 3)

    def test_failure_skips_runs_that_never_started(self):
        def run(report, save):
            report["stages"][0]["status"] = "failed"
            raise AssertionError("first run")

        with patch.dict(os.environ, ENV, clear=True), patch.object(readers.sys, "platform", "linux"), \
                patch.object(readers.capacity, "publish") as publish, redirect_stderr(StringIO()), \
                patch.object(readers, "run", side_effect=run):
            self.assertEqual(readers.main(["--output", "unused", "--shards", "2", "--pairs", "2"]), 1)
        self.assertEqual([stage["status"] for stage in publish.call_args.args[1]["stages"]],
                         ["failed"] + ["skipped"] * 3)


if __name__ == "__main__":
    unittest.main()
