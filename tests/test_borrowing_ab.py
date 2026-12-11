"""Schedule, immutability and receipt checks without local timing."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import benchmark_borrowing_ab as ab


class BorrowingABTests(unittest.TestCase):
    def test_adjacent_three_pairs_separate_guest_first_and_fourth(self):
        jobs = list(ab.jobs())
        self.assertEqual(jobs, list(ab.jobs()))
        self.assertEqual(len(jobs), 24)
        seen = {}
        for left, right in zip(jobs[::2], jobs[1::2]):
            self.assertEqual(left[:3], right[:3])
            self.assertEqual({left[3], right[3]}, set(ab.REFS))
            round_id, function, mode, first = left
            seen[round_id, function, mode] = first
        self.assertEqual(len(seen), 12)
        for round_id in range(ab.ROUNDS):
            self.assertCountEqual([first for (r, _, _), first in seen.items() if r == round_id],
                                  list(ab.REFS) * 2)
        for function in ab.FUNCTIONS:
            for mode in ab.MODES:
                self.assertNotEqual(seen[0, function, mode], seen[1, function, mode])
                self.assertEqual(seen[0, function, mode], seen[2, function, mode])

    def test_full_no_clock_oracle_schedule_for_both_compilers(self):
        jobs = ab.oracle_jobs()
        self.assertEqual(len(jobs), 42)
        for variant in ab.REFS:
            for function in ab.b.FUNCTIONS:
                self.assertEqual([(n, w) for v, f, n, w in jobs if (v, f) == (variant, function)],
                                 [(0, 0), (1, 0), (12, 0), (17, 0), (65, 0), (10000, 0), (10000, 3)])

    def test_shared_workload_and_host_dependencies_fail_closed(self):
        inputs = {path: ab.b.arena.sha((ab.b.ROOT / path).read_bytes()) for path in ab.SHARED}
        inputs['core/test.crk'] = 'same'
        snapshots = {name: {'sources': inputs.copy()} for name in ab.REFS}
        self.assertEqual(ab.shared_pins(snapshots), inputs)
        for path in inputs:
            with self.subTest(path=path), patch.dict(snapshots['candidate']['sources'], {path: 'changed'}):
                with self.assertRaisesRegex(AssertionError, 'Changed workload'):
                    ab.shared_pins(snapshots)

    def test_incomplete_preflight_never_enters_measurement(self):
        incomplete = {'format': ab.FORMAT, 'variants': ab.REFS, 'iterations': ab.ITERATIONS,
                      'node_flags': ab.b.arena.NODE_FLAGS, 'checks': []}
        with tempfile.TemporaryDirectory() as output:
            dest = Path(output)
            (dest / 'verification.json').write_text(json.dumps(incomplete))
            with patch.object(ab.b, 'execute', side_effect=AssertionError('unexpected measurement')):
                with self.assertRaisesRegex(AssertionError, 'Incomplete or incompatible'):
                    ab.measure(dest, {})
            self.assertFalse((dest / 'borrowing-ab-report.md').exists())

    def test_metric_summaries_keep_pairs_and_reject_missing_samples(self):
        samples = []
        for round_id, function, mode, variant in ab.jobs():
            base = (1, 100, 10)[round_id]
            changed = (2, 110, 30)[round_id]
            value = base if variant == 'baseline' else changed
            samples.append({'round': round_id, 'function': function, 'mode': mode, 'variant': variant,
                            'metrics': {metric: value * (i + 1) for i, metric in enumerate(ab.METRICS)}})
        summary = ab.summaries(samples)
        self.assertEqual(len(summary), 16)
        for row in summary:
            self.assertEqual(row['pairs'], 3)
            factor = ab.METRICS.index(row['metric']) + 1
            self.assertEqual(row['delta_ms'], {'min': factor, 'median': 10 * factor, 'max': 20 * factor})
            self.assertEqual(row['ratio'], {'min': 1.1, 'median': 2, 'max': 3})
        for malformed in (samples[:-1], samples + samples[:1], samples[::-1]):
            with self.assertRaisesRegex(AssertionError, 'paired samples'):
                ab.summaries(malformed)


if __name__ == '__main__':
    unittest.main()
