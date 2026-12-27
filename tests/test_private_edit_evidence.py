"""Small report fixtures for the CI evidence runner, without compiler workers."""
import unittest

from tools.bench import private_edit_evidence as evidence


def schedule():
    return {"steps": [
        {"kind": "cold", "name": "first request", "files": {"main.crk": "original", "lib.crk": "library"}},
        {"kind": "private", "name": "edit", "files": {"main.crk": "edited", "extra.crk": "extra"}},
        {"kind": "invalid", "name": "broken", "files": {"main.crk": "broken", "lib.crk": None}},
        {"kind": "recovery", "name": "undo", "files": {"main.crk": "edited", "lib.crk": "library"}},
    ]}


class StressEvidenceTests(unittest.TestCase):
    def test_cycle_boundary_restores_the_original_file_set(self):
        original = schedule()
        steps = evidence.repeated_schedule(original, 3)["steps"]
        self.assertEqual(len(steps), 12)
        self.assertEqual(steps[:4], original["steps"])
        self.assertEqual(steps[4], steps[8])
        self.assertEqual(steps[4]["kind"], "reversal")
        self.assertEqual(steps[4]["files"], {"main.crk": "original", "lib.crk": "library", "extra.crk": None})
        self.assertEqual(steps[5:8], original["steps"][1:])

    def test_sustained_cycles_require_reuse_and_repeat_the_same_results(self):
        saved = evidence.repeated_schedule(schedule(), 2)

        def ok(bundle, *, reused):
            return {"outcome": "ok", "bundle": bundle, "resident_kib": 100,
                    "module": {"fallback": None, "reused": reused}}

        fault = {"outcome": "fault", "resident_kib": 110, "published_kept": True,
                 "diagnostic": {"code": "E101", "message": "unknown name"},
                 "module": {"fallback": "E101", "reused": 0}}
        baseline = ok("original", reused=0)
        edited = ok("edited", reused=2)
        report = {"steps": 8, "failures": [], "not_covered": []}
        worker = {"arm": "module", "records": [baseline, edited, fault, edited] * 2, "peak_kib": 130}
        cycles, failures = evidence.stress_evidence(report, saved, worker, 4)
        self.assertEqual(failures, [])
        self.assertEqual(cycles[1]["private_edits_with_reuse"], 1)
        self.assertEqual(cycles[1]["resident_kib"]["max"], 110)
        self.assertEqual(cycles[1]["failed_edits"], 1)
        self.assertEqual(cycles[1]["undo_repairs"], 1)
        worker["records"][5] = {**ok("stale", reused=0), "resident_kib": None}
        _, failures = evidence.stress_evidence(report, saved, worker, 4)
        self.assertTrue(any("changed on reversal" in failure for failure in failures))
        self.assertIn("Stress cycle 2 has no private edits reusing modules", failures)
        self.assertIn("Stress cycle 2 has missing RSS samples", failures)
        worker["records"].pop()
        self.assertIn("Stress worker did not complete the sustained module schedule",
                      evidence.stress_evidence(report, saved, worker, 4)[1])


class KVEvidenceTests(unittest.TestCase):
    def test_target_is_observed_and_both_directions_are_required(self):
        requests = {"cold": {"ms": [350]}, "no change": {"ms": [150]},
                    **{label: {"ms": [210, 230]} for label in evidence.private.KV_EDITS}}
        memory = {"after_edit_bytes": 17_000_000,
                  "by_edit": {label: {"new": 17_000_000, "old": 17_000_000} for label in evidence.private.KV_EDITS}}
        worker = {"requests": requests, "answers_compared": 15, "memory": memory}
        report = {"emit_c": True, "collection": "off", "failures": [],
                  "projects": {"kv": {"candidate": [worker]}}}
        kv, failures = evidence.kv_evidence(report, samples=1, rounds=1)
        self.assertEqual(failures, [])
        self.assertEqual(kv["store_median_ms"], 220)
        self.assertEqual(kv["store_range_ms"], [210, 230])
        self.assertEqual(kv["target_ms"], 200)
        requests["store.crk"]["ms"].pop()
        memory["by_edit"]["store.crk"].pop("old")
        worker["answers_compared"] -= 1
        _, failures = evidence.kv_evidence(report, samples=1, rounds=1)
        self.assertEqual(len(failures), 3)


if __name__ == "__main__":
    unittest.main()
