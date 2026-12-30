"""Driver diagnosis in paired reader summaries. Scripted figures only, no socket or service."""
import unittest

from tools.bench import server_http_readers as readers
from tools.bench import server_http_shards as shards


WINDOW_MS = shards.http.WINDOW_SECONDS * 1000
TICK_US = readers.TICK_NS // 1000
TICKS = 1024 * shards.http.WINDOW_SECONDS * shards.http.SECOND // readers.TICK_NS


def complete(stage, p99=10, slowest=20, skipped=0, share=0.5):
    stage.update(status="passed",
                 windows=[{"readers": 1024, "in_window_replies": TICKS - skipped, "late_replies": 0,
                           "skipped_ticks": skipped,
                           "latency_us": {"p50": 1, "p95": 5, "p99": p99, "p100": slowest}}],
                 cohorts=[{"server": {"cpu_ms": 100, "max_observed_rss_bytes": 1000},
                           "driver": {"cpu_ms": share * WINDOW_MS, "max_observed_rss_bytes": 50}}])
    if stage["side"] == "sharded":
        stage["available_cpus"] = 4


def report(runs, pairs=2):
    """runs maps a side to the figures of that side in every pair, or lists them per stage."""
    stages = shards.pair_stages(pairs, 4)
    for position, stage in enumerate(stages):
        complete(stage, **(runs[stage["side"]] if isinstance(runs, dict) else runs[position]))
    return shards.aggregate(stages)


class DriverDiagnosis(unittest.TestCase):
    def test_busy_driver_that_sent_every_tick_is_not_saturated(self):
        result = report({"single": dict(p99=12, share=0.98), "sharded": dict(p99=9, share=0.97)})
        for pair in result["pairs"]:
            driver = pair["driver"]
            self.assertEqual(driver["verdict"], "driver_busy")
            for side in shards.SIDES:
                self.assertEqual((driver[side]["state"], driver[side]["near_one_core"]), ("on_schedule", True))
        self.assertEqual(result["pairs"][0]["driver"]["single"]["core_share"], 0.98)
        conclusion = result["conclusion"]
        self.assertEqual((conclusion["status"], conclusion["direction"], conclusion["reasons"]),
                         ("consistent_direction", "sharded_lower", []))
        self.assertEqual(conclusion["cautions"], ["driver_near_one_core"])
        self.assertEqual(conclusion["usable_pairs"], [1, 2])

    def test_late_sends_do_not_establish_saturation(self):
        slowest = TICK_US // 2
        for share in (0.98, 0.5):
            with self.subTest(share=share):
                result = report({"single": dict(slowest=slowest, skipped=100, share=share),
                                 "sharded": dict(p99=5, share=share)})
                driver = result["pairs"][0]["driver"]
                self.assertEqual((driver["single"]["state"], driver["sharded"]["state"]),
                                 ("late_sends", "on_schedule"))
                self.assertEqual(driver["single"]["near_one_core"], share == 0.98)
                self.assertEqual(driver["single"]["skipped_share"], round(100 / TICKS, 6))
                self.assertEqual(driver["verdict"], "driver_limited")
                conclusion = result["conclusion"]
                self.assertEqual((conclusion["status"], conclusion["direction"]), ("inconclusive", None))
                self.assertEqual(conclusion["reasons"], ["driver_limited_pairs"])
                self.assertEqual(conclusion["pair_verdicts"]["driver_limited"], 2)
                self.assertEqual(conclusion["usable_pairs"], [])

    def test_skips_with_slow_exchanges_are_not_blamed_on_the_driver(self):
        result = report({"single": dict(slowest=TICK_US // 2 + 1, skipped=100, share=0.98),
                         "sharded": dict(p99=5, share=0.98)})
        driver = result["pairs"][0]["driver"]
        self.assertEqual((driver["single"]["state"], driver["verdict"]),
                         ("unattributed_shortfall",) * 2)
        self.assertTrue(driver["single"]["near_one_core"])
        self.assertEqual(result["conclusion"]["reasons"], ["unattributed_shortfall_pairs"])
        self.assertEqual(result["conclusion"]["cautions"], [])

    def test_clean_pairs_can_still_be_inconclusive(self):
        result = report([dict(p99=10), dict(p99=16), dict(p99=8), dict(p99=12)])
        conclusion = result["conclusion"]
        self.assertEqual(conclusion["pair_verdicts"], {"clean": 2, "driver_busy": 0, "driver_limited": 0,
                                                       "unattributed_shortfall": 0})
        self.assertEqual((conclusion["status"], conclusion["reasons"], conclusion["cautions"]),
                         ("inconclusive", ["mixed_direction"], []))
        same = report({"single": dict(p99=10), "sharded": dict(p99=10)})["conclusion"]
        self.assertEqual(same["reasons"], ["mixed_direction"])
        higher = report({"single": dict(p99=10), "sharded": dict(p99=11)})["conclusion"]
        self.assertEqual((higher["status"], higher["direction"]), ("consistent_direction", "sharded_higher"))

    def test_one_limited_pair_and_partial_evidence_are_named(self):
        limited = dict(slowest=20, skipped=8, share=0.98)
        result = report([dict(p99=12), dict(p99=9), limited, dict(p99=12)])
        conclusion = result["conclusion"]
        self.assertEqual(conclusion["reasons"], ["driver_limited_pairs"])
        self.assertEqual(conclusion["usable_pairs"], [1])
        stages = shards.pair_stages(2, 4)[:2]
        for stage in stages:
            complete(stage, p99=12 if stage["side"] == "single" else 9)
        partial = shards.aggregate(stages)["conclusion"]
        self.assertEqual((partial["status"], partial["reasons"]), ("inconclusive", ["unbalanced_order"]))

    def test_diagnosis_adds_no_metric_and_keeps_run_figures(self):
        result = report({"single": dict(), "sharded": dict()})
        self.assertNotIn("driver", result["metrics"])
        self.assertEqual(set(result["pairs"][0]["difference"]), set(result["pairs"][0]["single"]))
        self.assertEqual(result["conclusion"]["metric"], "latency_p99_us")


if __name__ == "__main__":
    unittest.main()
