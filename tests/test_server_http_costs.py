"""HTTP admission, concurrent requests and run-queue evidence on scripted data."""
import unittest
from unittest.mock import patch

from tests.test_http_driver_diagnosis import complete
from tests.test_http_reader_schedule import MS, read, window
from tools.bench import server_http_costs as costs
from tools.bench import server_http_readers as readers
from tools.bench import server_http_shards as shards


def depth(starts, times):
    return costs.outstanding(starts, [({}, group) for group in times], 100)


class ReaderCosts(unittest.TestCase):
    def test_depth_includes_idle_time_and_clips_at_both_ends(self):
        # [0,20), [10,25), [25,40), [90,100). Depth two only from 10 to 20.
        data = depth([[-1, 25], [10, 90]], [[21, 15], [15, 50]])
        self.assertEqual(data, {"mean": 0.6, "p95": 2, "max": 2, "idle_share": 0.5})

    def test_touching_exchanges_and_empty_intervals_do_not_raise_peak(self):
        data = depth([[0], [10, 12]], [[10], [2, 0]])
        self.assertEqual((data["mean"], data["p95"], data["max"]), (0.12, 1, 1))
        self.assertEqual(depth([[95]], [[5]])["p95"], 0)
        self.assertEqual(depth([[]], [[]])["idle_share"], 1)

    def test_depth_requires_one_valid_exchange_per_send(self):
        for starts, times in (([5, 6], [2, 3]), ([10], [-1]), ([100], [3])):
            with self.assertRaisesRegex(AssertionError, "depth-one"):
                depth([starts], [times])
        with self.assertRaises(ValueError):
            depth([[0]], [[]])

    def test_driver_reuses_clock_readings_and_discards_offsets(self):
        result = read([0, 0, 110 * MS, 110 * MS, 150 * MS, 1001 * MS], 2)
        self.assertEqual(result[0][readers.RAW_START], [0, 150 * MS])
        report = {"readers": 1}
        with patch.object(readers.http, "WINDOW_SECONDS", 1):
            readers.summarize(report, [result])
        self.assertEqual(report["outstanding"]["mean"], 0.96)
        self.assertNotIn(readers.RAW_START, report["clients"][0])
        self.assertEqual(report["late_replies"], 1)
        result[0].update(peer=1, send_start_ns=[1])
        with self.assertRaisesRegex(AssertionError, "reader set"):
            readers.summarize(report, [result])
        self.assertNotIn(readers.RAW_START, report["clients"][0])

    def test_complete_ordered_connection_tranches_only(self):
        data = dict(elapsed_ms=10, bind_ms=0.25, connect_ms=1, server_cpu_ms=2, driver_user_ms=3, driver_system_ms=4)
        stage = {"size": 20, "tranches": [{**data, "from": i, "to": i + 10} for i in (0, 10)]}
        costs.admission(stage)
        self.assertEqual(stage["admission"], {"connections": 20, **{k: 2 * v for k, v in data.items()}})
        for tranches in (stage["tranches"][:1], stage["tranches"][::-1]):
            with self.assertRaisesRegex(AssertionError, "admission"):
                costs.admission({"size": 20, "tranches": tranches})

    def test_distinct_driver_and_service_costs_and_exact_reply_denominator(self):
        samples = [(MS, 1, 1)] * 3 + [(3 * MS, MS + 1, 2), (9 * MS, 1, 4), (5 * MS, 1, 3)]
        row = {"verified_replies": 10, "in_window_replies": 8}
        with patch.object(costs, "counters", side_effect=samples), \
                patch.object(costs.time, "monotonic_ns", side_effect=[10, 10 + 20 * MS]), \
                costs.tasks(row, [1, 2]):
            pass
        self.assertEqual(row["tasks"]["elapsed_ms"], 20)
        self.assertEqual(costs.metrics(row), {
            "driver_task_cpu_ms": 2, "driver_task_us_per_reply": 200, "driver_runqueue_ms": 1,
            "server_task_cpu_ms": 12, "server_task_us_per_reply": 1200, "server_runqueue_ms": 0,
            "busiest_server_cpu_ms": 8})
        row["tasks"]["servers"][0] = None
        self.assertEqual(set(costs.metrics(row)), {"driver_task_cpu_ms", "driver_task_us_per_reply", "driver_runqueue_ms"})

    def test_missing_or_unreliable_counters_stay_unmeasured(self):
        for value in ("1 2", "1 0 0", "0 0 1", "1 -1 1", "1 1 bad"):
            with patch.object(costs.Path, "read_text", return_value=value):
                self.assertIsNone(costs.counters(1))
        with patch.object(costs.Path, "read_text", side_effect=PermissionError()):
            self.assertIsNone(costs.counters(1))
        with patch.object(costs.Path, "read_text", return_value="100 0 1\n"):
            before = costs.counters(1)
        self.assertIsNone(costs.delta(before, (99, 1, 2)))
        self.assertIsNone(costs.delta(before, (200, 0, 2))["runqueue_ms"])

    def test_cohorts_and_pairs_only_compare_complete_metrics(self):
        windows = [window(i) for i in (1, 2)]
        for i, row in enumerate(windows):
            row["outstanding"] = {"p95": i + 1}
            row["replies_per_second"] = i + 20
        summary = readers.cohort_summary(1024, windows, 2)
        self.assertEqual(summary["median_window_costs"]["outstanding_p95"], 1.5)
        self.assertEqual(summary["median_window_p95_us"], 2)
        self.assertEqual(summary["median_window_replies_per_second"], 20.5)
        del windows[1]["outstanding"]
        self.assertNotIn("median_window_costs", readers.cohort_summary(1024, windows, 2))
        stages = shards.pair_stages(2, 2)
        for stage in stages:
            single = stage["side"] == "single"
            complete(stage)
            stage["admission"] = {"elapsed_ms": 3 if single else 4}
            stage["windows"][0].update(outstanding={"mean": 8 if single else 5}, replies_per_second=100)
        report = shards.aggregate(stages)
        self.assertEqual(report["metrics"]["outstanding_mean"]["difference"]["median"], -3)
        self.assertEqual(report["metrics"]["admission_elapsed_ms"]["difference"]["median"], 1)
        self.assertEqual(report["metrics"]["replies_per_second"]["difference"]["median"], 0)
        del stages[-1]["windows"][0]["outstanding"]
        self.assertNotIn("outstanding_mean", shards.aggregate(stages)["metrics"])
