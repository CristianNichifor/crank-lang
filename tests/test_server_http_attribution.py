"""Saved depth-one HTTP receipts only. No listener, process or event loop."""
from copy import deepcopy
import unittest

from tests.test_server_http_drivers import window
from tools.bench import server_http_attribution as offline
from tools.bench import server_http_drivers as drivers
from tools.bench import server_http_readers as readers


def receipt(number=1, n=64, *, suffix=0, delayed=0, exchange=0, late=0):
    """Only the final peer has losses. Its phase is global across both drivers."""
    row = window(number, n)
    missing = suffix + delayed + exchange
    sends = 80 * n - missing
    misses = dict(unsent_final_ticks=suffix, late_send_ticks=delayed, exchange_ticks=exchange)
    row.update(in_window_replies=sends - late, verified_replies=sends, skipped_ticks=missing,
               late_replies=late, replies_per_second=(sends - late) / 4)
    row["send_schedule"].update(misses, sends=sends, readers_with_unsent_final_tick=int(bool(suffix)))
    for index, generator in enumerate(row["generators"]):
        own = index == row["drivers"] - 1
        generator["verified_replies"] -= missing if own else 0
        generator["schedule"] = {**(misses if own else dict.fromkeys(misses, 0)),
                                 "final_by_cutoff": dict(timer=suffix if own else 0, already_late=0, after_resume=0),
                                 "timer_late_us": None, "pre_send_us": None}
    row["clients"] = [dict(peer=peer, verified_replies=80, replies_per_second=[20] * 4,
                           late_send_ticks=0, unsent_final_ticks=0, unsent_final_late_us=None)
                      for peer in readers.slots(n)]
    row["clients"][-1].update(verified_replies=80 - missing, replies_per_second=[20] * 3 + [20 - missing - late],
                              late_send_ticks=delayed, unsent_final_ticks=suffix,
                              unsent_final_late_us=suffix * 50000 if suffix else None)
    return row


class Attribution(unittest.TestCase):
    def test_all_twelve_windows_keep_the_full_denominator(self):
        windows = []
        comparisons = []
        for n in readers.READERS:
            cohort = [receipt(i, n, suffix=int(i == 2), late=int(i == 3)) for i in range(1, 5)]
            windows.extend(cohort)
            comparisons.append(drivers.compare(n, cohort))
        stage = dict(status="passed", compare_drivers=True, occupied=100000,
                     windows_per_cohort=4, windows=windows, comparisons=comparisons)
        report = dict(schema="crank.http-reader-drivers.v1", status="passed", target=100000,
                      pipeline=1, tick_ns=50_000_000, window_seconds=4, reader_counts=list(readers.READERS),
                      stages=[stage], host={}, idle_closed=99999, reopened_items=13)
        original = deepcopy(report)
        result = offline.analyze(report)
        self.assertEqual(original, report)
        counts = result["counts"]
        self.assertEqual((counts["opportunities"], counts["earlier_opportunities"], counts["final_opportunities"]),
                         (430080, 424704, 5376))
        self.assertEqual((counts["verified_replies"], counts["in_window_replies"]), (430077, 430074))
        self.assertEqual((counts["final_skipped_min"], counts["final_late_replies"]), (3, 3))
        self.assertEqual(result["max_unsent_final_budget_ns"], 781250)
        for field in ("idle_closed", "reopened_items"):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "drain or recovery"):
                offline.analyze({**report, field: report[field] - 1})
            with self.subTest(missing=field), self.assertRaises(ValueError):
                offline.analyze({k: v for k, v in report.items() if k != field})
        stage["windows"][0]["verified_before"] -= 1
        with self.assertRaisesRegex(AssertionError, "receipts"):
            offline.analyze(report)
        stage["windows"].pop()
        with self.assertRaisesRegex(ValueError, "stage"):
            offline.analyze(report)

    def test_multiple_ticks_at_one_wake_only_lose_one_final_tick(self):
        result = offline.attribute(receipt(2, 1024, suffix=3, delayed=1, exchange=2))
        counts = result["counts"]
        self.assertEqual(counts["cutoff_timer"], 3)
        self.assertEqual((counts["final_skipped_min"], counts["earlier_skipped_min"]), (1, 5))
        self.assertEqual(counts["unresolved_skips"], 0)
        self.assertEqual(result["final_exceptions"][0]["remaining_ns"], 48829)

    def test_never_infer_the_position_of_an_exchange_or_delayed_send(self):
        counts = offline.attribute(receipt(exchange=2, delayed=1, late=1))["counts"]
        self.assertEqual((counts["final_skipped_min"], counts["earlier_skipped_min"]), (0, 2))
        self.assertEqual((counts["unresolved_skips"], counts["unresolved_late_replies"]), (1, 1))
        self.assertEqual(counts["late_replies"], 1)

    def test_malformed_or_contradictory_evidence_fails(self):
        for fault in ("phase", "counts", "cutoff", "driver", "progress"):
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                row = receipt(2, suffix=1)
                if fault == "phase":
                    row["clients"].reverse()
                if fault == "counts":
                    row["clients"][-1]["replies_per_second"][-1] -= 1
                if fault == "cutoff":
                    row["clients"][-1]["unsent_final_late_us"] = 781.249
                if fault == "driver":
                    row["generators"].reverse()
                if fault == "progress":
                    row["clients"][0]["replies_per_second"] = [20, 0, 40, 20]
                offline.attribute(row)


def timed_receipt(number=1, **options):
    window = receipt(number, **options)
    for row in window["clients"]:
        row["edge"] = dict(earlier_crossings=0, ticks_before_final=0, entry_ns=-2000, resumed_ns=100, decision_ns=200)
    return window


class RecordedEdge(unittest.TestCase):
    def test_paired_report_preserves_denominator_and_rejects_mixed_instrumentation(self):
        windows = [timed_receipt(i, n=n) for n in readers.READERS for i in range(1, 5)]
        stage = dict(status="passed", compare_drivers=True, occupied=100000,
                     windows_per_cohort=4, windows=windows)
        report = dict(schema="crank.http-reader-drivers.v1", status="passed", target=100000,
                      pipeline=1, tick_ns=50_000_000, window_seconds=4, reader_counts=list(readers.READERS),
                      stages=[stage], host={}, idle_closed=99999, reopened_items=13)

        def compare():
            stage["comparisons"] = [drivers.compare(n, windows[4*i:4*i+4]) for i, n in enumerate(readers.READERS)]
            return offline.analyze(report)

        result = compare()
        self.assertEqual(result["counts"]["in_window_replies"], 430080)
        self.assertEqual(sum(b["sent"] for item in result["windows"] for b in item["boundaries"]), 5376)
        windows[0] = receipt(1)
        with self.assertRaisesRegex(ValueError, "incomplete HTTP edge comparison"):
            compare()

    def test_driver_split_preserves_global_budgets_and_includes_unsent_attempts(self):
        window = timed_receipt(2, n=1024, suffix=1)
        last = window["clients"][-1]
        last["edge"].update(earlier_crossings=3, resumed_ns=48829, decision_ns=48831)
        last["unsent_final_late_us"] = 48.831
        metrics = drivers.observe(window)
        self.assertEqual((metrics["earlier_sent"], metrics["earlier_crossings"]), (1024 * 79, 3))
        self.assertEqual((metrics["final_attempts"], metrics["final_skipped"]), (1024, 1))
        report = offline.attribute(window)
        first = report["boundaries"][0]
        self.assertEqual((first["through_ns"], first["sent"], first["unsent_final_ticks"]), (250000, 4, 1))
        self.assertEqual(first["earlier_sent"], 5 * 79)
        self.assertEqual(first["final_decision_late_us"]["p100"], 48.831)
        self.assertEqual(report["final_exceptions"][0]["remaining_ns"], 48829)

    def test_final_skips_and_prior_late_reply_are_no_longer_ambiguous(self):
        for delayed in (False, True):
            with self.subTest(delayed=delayed):
                row = timed_receipt(delayed=int(delayed), exchange=int(not delayed), late=1)
                edge = row["clients"][-1]["edge"]
                edge["ticks_before_final"] = 1
                if delayed:
                    edge.update(earlier_crossings=1, decision_ns=readers.TICK_NS)
                result = offline.attribute(row)
                self.assertEqual(result["final_exceptions"][0]["state"],
                                 "late_send_ticks" if delayed else "exchange_ticks")
                counts = result["counts"]
                self.assertEqual((counts["final_skipped_min"], counts["earlier_skipped_min"],
                                  counts["unresolved_skips"]), (1, 0, 0))
                self.assertEqual((counts["earlier_late_replies"], counts["final_late_replies"]), (1, 0))
                self.assertEqual(drivers.observe(row)["final_attempts"], 63)
                edge["ticks_before_final"] = 0
                edge["decision_ns"] = 200
                counts = offline.attribute(row)["counts"]
                self.assertEqual((counts["earlier_skipped_min"], counts["final_late_replies"]), (1, 1))

    def test_earlier_cutoff_has_no_final_sample_and_does_not_count_twice(self):
        row = timed_receipt(suffix=2)
        row["clients"][-1]["edge"].update(ticks_before_final=1, resumed_ns=99999999, decision_ns=100_000_000)
        result = offline.attribute(row)
        self.assertEqual((result["counts"]["earlier_skipped_min"], result["counts"]["final_skipped_min"]), (1, 1))
        group = result["boundaries"][0]
        self.assertEqual(group["final_attempts"], 0)
        self.assertIsNone(group["final_decision_late_us"])
        row["clients"][-1]["edge"]["resumed_ns"] = 0
        with self.assertRaisesRegex(ValueError, "cutoffs disagree"):
            offline.attribute(row)

    def test_missing_and_inconsistent_edge_records_are_rejected(self):
        for bad in (None, {"earlier_crossings": 80}, {"entry_ns": 10}, {"resumed_ns": 300},
                    {"decision_ns": 781250}, {"ticks_before_final": 1}, {"entry_ns": True}):
            with self.subTest(bad=bad), self.assertRaisesRegex(AssertionError, "HTTP edge"):
                row = timed_receipt()
                if bad is None:
                    del row["clients"][-1]["edge"]
                else:
                    row["clients"][-1]["edge"].update(bad)
                offline.attribute(row)
