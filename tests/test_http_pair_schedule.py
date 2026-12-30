"""Paired HTTP conclusions from scripted windows, without sockets or a service."""
import unittest

from tests.test_http_driver_diagnosis import TICK_US, complete
from tests.test_http_reader_schedule import schedule
from tools.bench import server_http_shards as shards


def comparison(*timings, slowest=1000):
    stages = shards.pair_stages(2, 4)
    for stage, timing in zip(stages, timings, strict=True):
        skipped = sum(timing[key] for key in shards.SCHEDULE_TICKS) if timing else 0
        complete(stage, p99=12 if stage["side"] == "single" else 9, slowest=slowest, skipped=skipped, share=0.98)
        if timing:
            window = stage["windows"][0]
            window["send_schedule"] = dict(timing, sends=window["in_window_replies"])
    return shards.aggregate(stages)


class PairSchedule(unittest.TestCase):
    def test_busy_but_complete_windows_keep_their_direction(self):
        result = comparison(schedule(1000), schedule(5), schedule(5), schedule(1000))
        conclusion = result["conclusion"]
        self.assertEqual(conclusion["usable_pairs"], [1, 2])
        self.assertEqual(conclusion["direction"], "sharded_lower")
        self.assertEqual(conclusion["cautions"], ["driver_near_one_core"])

    def test_skip_location_overrides_half_tick_inference(self):
        for timing, slowest, verdict, state in (
            (schedule(TICK_US, late=1), 30_000, "late_sends", "late_sends"),
            (schedule(10, unsent=3), 30_000, "unsent_final_only", "late_sends"),
            # A send starting 49.5 ms late can cross a tick in a 1 ms exchange.
            (schedule(49_500, exchange=1), 1000, "outstanding_exchange", "unattributed_shortfall"),
        ):
            with self.subTest(verdict=verdict):
                result = comparison(timing, schedule(10), schedule(10), timing, slowest=slowest)
                for pair in result["pairs"]:
                    self.assertEqual(pair["driver"]["single"]["state"], state)
                    self.assertEqual(pair["driver"]["verdict"], verdict)
                conclusion = result["conclusion"]
                self.assertEqual(conclusion["pair_verdicts"][verdict], 2)
                self.assertEqual(conclusion["reasons"], [verdict + "_pairs"])
                self.assertEqual(conclusion["usable_pairs"], [])
                self.assertEqual(conclusion["status"], "inconclusive")
                self.assertIsNone(conclusion["direction"])

    def test_mixed_misses_within_and_across_runs(self):
        result = comparison(schedule(TICK_US, late=2, unsent=1), schedule(5),
                            schedule(49_500, exchange=1), schedule(TICK_US, late=2))
        self.assertEqual(result["conclusion"]["pair_verdicts"]["mixed_shortfall"], 2)
        self.assertEqual(result["conclusion"]["reasons"], ["mixed_shortfall_pairs"])
        self.assertEqual(result["pairs"][1]["difference"]["exchange_ticks"], 1)
        self.assertEqual(result["pairs"][1]["difference"]["late_send_ticks"], -2)

    def test_one_missed_final_timer_does_not_discard_the_other_pair(self):
        result = comparison(schedule(5), schedule(5, unsent=1), None, None)
        conclusion = result["conclusion"]
        self.assertEqual(conclusion["usable_pairs"], [2])
        self.assertEqual(conclusion["reasons"], ["unsent_final_only_pairs"])
        self.assertEqual(conclusion["cautions"], ["driver_near_one_core"])
        self.assertNotIn("exchange_ticks", result["metrics"])

    def test_unmeasured_skips_prevent_a_final_only_verdict(self):
        stages = shards.pair_stages(2, 4)
        for stage in stages:
            complete(stage, skipped=1)
        stages[0]["windows"][0]["send_schedule"] = schedule(10, unsent=1)
        result = shards.aggregate(stages)
        self.assertEqual(result["pairs"][0]["driver"]["verdict"], "unattributed_shortfall")
        self.assertEqual(result["pairs"][1]["driver"]["verdict"], "driver_limited")

    def test_old_pairs_keep_the_original_conclusion(self):
        # Skips in run order from the first two pairs recorded in docs/guides/ci.md.
        stages = shards.pair_stages(2, 4)
        for stage, skipped in zip(stages, (59, 0, 1, 15), strict=True):
            complete(stage, slowest=3500, skipped=skipped)
        result = shards.aggregate(stages)
        self.assertEqual(result["conclusion"]["reasons"], ["driver_limited_pairs"])
        self.assertEqual(result["conclusion"]["pair_verdicts"],
                         {"clean": 0, "driver_busy": 0, "driver_limited": 2, "unattributed_shortfall": 0})
        self.assertNotIn("exchange_ticks", result["metrics"])


if __name__ == "__main__":
    unittest.main()
