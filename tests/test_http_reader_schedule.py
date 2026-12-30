"""Send lateness against the scheduled tick. Scripted clock, no sockets or event loop."""
import unittest
from unittest.mock import AsyncMock, Mock, patch

from tools.bench import server_http_readers as trial
from tools.bench import server_http_shards as shards


MS = 1_000_000


def finish(coroutine):
    try:
        coroutine.send(None)
    except StopIteration as result:
        return result.value
    raise AssertionError("unexpected real asynchronous wait")


def read(times, replies):
    """One reader over a one second window, with every clock reading scripted."""
    peer = Mock()
    loop = Mock(sock_sendall=AsyncMock(), sock_recv=AsyncMock(side_effect=[b"ab"] * replies))
    with patch.object(trial.time, "monotonic_ns", side_effect=times), \
            patch.object(trial.http, "WINDOW_SECONDS", 1), patch.object(trial.asyncio, "sleep"):
        return finish(trial.reader(loop, 0, peer, 0, 0, [(b"A", b"ab")]))


def schedule(p99, unsent=0, late=0, exchange=0):
    return {"sends": 10, "late_us": {"p50": 1, "p95": p99, "p99": p99, "p100": p99 + 1},
            "late_send_ticks": late, "unsent_final_ticks": unsent, "readers_with_unsent_final_tick": unsent,
            "unsent_final_late_us": None, "exchange_ticks": exchange}


def window(number=1, skipped=0, timing=None):
    row = {"number": number, "readers": shards.PAIR_READERS[0], "status": "passed",
           "latency_us": {"p50": 1, "p95": 2, "p99": 3, "p100": 4},
           "fairness": {"minimum": 1, "median": 1, "maximum": 1, "weakest_peer": 0, "minimum_to_median": 1.0},
           "verified_replies": 10, "in_window_replies": 10, "late_replies": 0, "skipped_ticks": skipped,
           "resources": {name: {"cpu_ms": 100} for name in ("server", "driver")}}
    for name in ("server", "driver"):
        for edge in ("before", "after"):
            row[f"{name}_{edge}"] = {"rss_bytes": 7}
    if timing is not None:
        row["send_schedule"] = timing
    return row


def stage(pair, side, skipped=0, timing=None):
    row = window(skipped=skipped, timing=timing)
    result = {"status": "passed", "pair": pair, "side": side, "windows": [row],
              "cohorts": [trial.cohort_summary(row["readers"], [row], 1)]}
    if side == "sharded":
        result.update(shards=2, available_cpus=4)
    return result


class ReaderScheduleTest(unittest.TestCase):
    def test_on_time_sends_record_no_lateness_and_no_extra_clock_reads(self):
        # The exchange spans two ticks, but both sends leave exactly on their tick.
        row, samples = read([0, 0, 110 * MS, 110 * MS, 150 * MS, 1001 * MS], 2)
        self.assertEqual(samples, [110 * MS, 851 * MS])
        self.assertEqual(row[trial.RAW_LATE], [0, 0])
        self.assertEqual((row["late_send_ticks"], row["unsent_final_ticks"], row["unsent_final_late_us"]),
                         (0, 0, None))

    def test_late_send_and_unsent_final_ticks_are_separate_from_latency(self):
        # Send 120 ms late, then 1 ms late, then wake after the window for the 200 ms tick.
        times = [0, 120 * MS, 130 * MS, 130 * MS, 151 * MS, 160 * MS, 200 * MS, 1000 * MS + 500_000]
        row, samples = read(times, 2)
        self.assertEqual(samples, [10 * MS, 9 * MS])
        self.assertEqual(row[trial.RAW_LATE], [120 * MS, MS])
        self.assertEqual(row["late_send_ticks"], 2)
        self.assertEqual(row["unsent_final_ticks"], 16)
        self.assertEqual(row["unsent_final_late_us"], 800_500)
        self.assertEqual(row["replies_per_second"], [2])

        report = {"readers": 1}
        with patch.object(trial.http, "WINDOW_SECONDS", 1):
            trial.summarize(report, [(row, samples)])
        self.assertEqual(report["skipped_ticks"], 18)
        self.assertEqual(report["late_replies"], 0)
        self.assertEqual(report["latency_us"], {"p50": 9000, "p95": 10000, "p99": 10000, "p100": 10000})
        self.assertEqual(report["send_schedule"], {
            "sends": 2, "late_us": {"p50": 1000, "p95": 120_000, "p99": 120_000, "p100": 120_000},
            "late_send_ticks": 2, "unsent_final_ticks": 16, "readers_with_unsent_final_tick": 1,
            "unsent_final_late_us": {"minimum": 800_500, "maximum": 800_500}, "exchange_ticks": 0})
        self.assertNotIn(trial.RAW_LATE, report["clients"][0])

    def test_ticks_lost_during_an_exchange_are_not_driver_lateness(self):
        row, samples = read([0, 0, 110 * MS, 110 * MS, 150 * MS, 1001 * MS], 2)
        report = {"readers": 1}
        with patch.object(trial.http, "WINDOW_SECONDS", 1):
            trial.summarize(report, [(row, samples)])
        timing = report["send_schedule"]
        self.assertEqual((timing["late_send_ticks"], timing["unsent_final_ticks"], timing["exchange_ticks"]),
                         (0, 0, 18))
        self.assertIsNone(timing["unsent_final_late_us"])
        self.assertEqual(report["late_replies"], 1)

    def test_rows_without_send_timing_summarize_as_before(self):
        data = [({"peer": slot, "replies_per_second": [1] * 4, "verified_replies": 4}, [1000] * 4)
                for slot in trial.slots(2)]
        report = {"readers": 2}
        trial.summarize(report, data)
        self.assertNotIn("send_schedule", report)
        self.assertEqual(report["skipped_ticks"], 152)

    def test_raw_values_leave_the_report_even_when_a_check_fails(self):
        row = {"peer": 9, "replies_per_second": [1] * 4, "verified_replies": 4, trial.RAW_LATE: [0] * 4}
        report = {"readers": 1}
        with self.assertRaisesRegex(AssertionError, "incorrect HTTP reader set"):
            trial.summarize(report, [(row, [1000] * 4)])
        self.assertNotIn(trial.RAW_LATE, report["clients"][0])


class ScheduleSummaryTest(unittest.TestCase):
    def test_cohort_sums_ticks_and_names_the_latest_window(self):
        windows = [window(1, timing=schedule(5, unsent=1)), window(2, timing=schedule(9, late=2, exchange=3))]
        summary = trial.cohort_summary(windows[0]["readers"], windows, 2)
        self.assertEqual(summary["send_schedule"], {
            "median_window_late_p99_us": 7, "worst_late_p99": {"window": 2, "us": 9}, "max_late_us": 10,
            "late_send_ticks": 2, "unsent_final_ticks": 1, "exchange_ticks": 3})

    def test_cohort_without_timing_in_every_window_omits_it(self):
        windows = [window(1, timing=schedule(5)), window(2)]
        self.assertNotIn("send_schedule", trial.cohort_summary(windows[0]["readers"], windows, 2))

    def test_measured_timing_is_reported_without_changing_the_driver_state(self):
        old = shards.observe(stage(1, "single", skipped=3))
        new = shards.observe(stage(1, "single", skipped=3, timing=schedule(40, unsent=3)))
        self.assertNotIn("send_late_p99_us", old)
        self.assertEqual({name: new[name] for name in old}, old)
        self.assertEqual((new["send_late_p99_us"], new["send_late_max_us"], new["unsent_final_ticks"]), (40, 41, 3))
        before, after = shards.diagnose_driver(old), shards.diagnose_driver(new)
        self.assertNotIn("send_schedule", before)
        self.assertEqual(after.pop("send_schedule"), {"late_p99_us": 40, "late_max_us": 41, "late_send_ticks": 0,
                                                     "unsent_final_ticks": 3, "exchange_ticks": 0})
        self.assertEqual(after, before)
        self.assertEqual(before["state"], "late_sends")

    def test_pairs_compare_timing_only_when_every_pair_measured_it(self):
        timed = [stage(1, "single", timing=schedule(5)), stage(1, "sharded", skipped=2, timing=schedule(8, unsent=2)),
                 stage(2, "sharded", timing=schedule(6)), stage(2, "single", timing=schedule(6))]
        report = shards.aggregate(timed)
        self.assertEqual(report["pairs"][0]["difference"]["unsent_final_ticks"], 2)
        self.assertEqual(report["metrics"]["send_late_p99_us"]["difference"],
                         {"minimum": 0, "median": 1.5, "maximum": 3})
        mixed = timed[:2] + [stage(2, "sharded"), stage(2, "single")]
        report = shards.aggregate(mixed)
        self.assertNotIn("send_late_p99_us", report["metrics"])
        self.assertIn("latency_p99_us", report["metrics"])
        self.assertEqual(report["completed_pairs"], 2)


if __name__ == "__main__":
    unittest.main()
