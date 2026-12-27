"""Small report fixtures for the CI evidence runner, without compiler workers."""
import struct
import unittest
from unittest.mock import patch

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


class InstructionCounterTests(unittest.TestCase):
    def counter(self):
        bench = evidence.private
        with (patch.object(bench.sys, "platform", "linux"), patch.object(bench.platform, "machine", return_value="x86_64"),
              patch.object(bench.ctypes, "CDLL") as library):
            library.return_value.syscall.return_value = 901
            return bench.InstructionCounter()

    def test_instruction_interval_and_descriptor(self):
        counter = self.counter()
        samples = []
        snapshots = [struct.pack("QQQ", *row) for row in ((10, 9, 8), (140, 49, 48))]
        with patch.object(evidence.private.os, "read", side_effect=snapshots):
            counter.record(samples, counter.snapshot(), counter.snapshot())
        self.assertEqual(samples, [130])
        self.assertIsNone(counter.unavailable)
        with patch.object(evidence.private.os, "close") as close:
            counter.close()
            close.assert_called_once_with(901)

    def test_missing_and_partial_intervals(self):
        for result in (b"", OSError("read failed")):
            counter = self.counter()
            with patch.object(evidence.private.os, "read", side_effect=[result]):
                self.assertIsNone(counter.snapshot())
                self.assertIn("read", counter.unavailable)
        for end in ((100, 8, 4), (100, 0, 0), (0, 8, 8)):
            counter = self.counter()
            counts = []
            counter.record(counts, (0, 0, 0), end)
            self.assertTrue(counter.unavailable)
            self.assertFalse(counts)

    def test_incomplete_round_omits_summary_counts(self):
        row = {"ms": [2], "instructions": [100], "modules": 1, "rechecked": [[]]}
        rounds = [{"requests": {"body": row}}, {"requests": {"body": {**row, "instructions": []}}}]
        summary = evidence.private.summary(rounds, "body")
        self.assertIsNone(summary["instructions"])
        self.assertEqual(summary["ms"], 2)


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
        self.assertEqual(kv["request_ms"]["cold"], {"samples": 1, "min": 350, "median": 350, "max": 350})
        self.assertEqual(kv["request_ms"]["main.crk"]["median"], 220)
        self.assertIsNone(kv["compiler_instructions"])
        for row in requests.values():
            row["instructions"] = [100, 201][:len(row["ms"])]
        kv, failures = evidence.kv_evidence(report, samples=1, rounds=1)
        self.assertFalse(failures)
        self.assertEqual(kv["compiler_instructions"]["store.crk"],
                         {"samples": 2, "min": 100, "median": 150.5, "max": 201})
        record = {"schedule_sha256": "fixture", "steps": 0, "module_peak_kib": None, "cycles": [], "failures": []}
        self.assertIn("| store.crk | 2 | 100 | 150.5 | 201 |", evidence.describe({**record, "kv": kv}))
        worker["counter_unavailable"] = "denied"
        kv, failures = evidence.kv_evidence(report, samples=1, rounds=1)
        self.assertFalse(failures)
        self.assertIsNone(kv["compiler_instructions"])
        display = evidence.describe({**record, "kv": kv})
        self.assertIn("Round 1 reported denied", display)
        self.assertIn("| commands.crk | 2 | 210.0 | 220.0 | 230.0 |", display)
        requests["store.crk"]["ms"].pop()
        memory["by_edit"]["store.crk"].pop("old")
        worker["answers_compared"] -= 1
        _, failures = evidence.kv_evidence(report, samples=1, rounds=1)
        self.assertEqual(len(failures), 3)


if __name__ == "__main__":
    unittest.main()
