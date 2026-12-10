"""Paired config-arena A/B harness: schedule, shared hosts and guest trace checks."""
import json
import unittest

import benchmark_config_arena_ab as ab


class ScheduleTests(unittest.TestCase):
    def test_every_cell_pairs_both_variants_back_to_back_and_alternates(self):
        jobs = list(ab.jobs(4, ['large', 'medium']))
        self.assertEqual(jobs, list(ab.jobs(4, ['large', 'medium'])))
        self.assertEqual(len(jobs), 4 * 3 * 2 * 2)
        first = {}
        for index in range(0, len(jobs), 2):
            a, b = jobs[index], jobs[index + 1]
            self.assertEqual(a[:4], b[:4])
            self.assertEqual({a[4], b[4]}, set(ab.VARIANTS))
            round_id, *cell = a[:4]
            first.setdefault(tuple(cell), {})[round_id] = a[4]
        for cell, starters in first.items():
            with self.subTest(cell=cell):
                self.assertEqual(starters[0], starters[2])
                self.assertNotEqual(starters[0], starters[1])
                self.assertEqual(starters[1], starters[3])

    def test_trees_must_share_workload_and_host_adapters(self):
        same = {name: 'x' for name in ab.SHARED}
        snapshots = {'baseline': {'sources': {**same, 'core/map.uni': 'a'}},
                     'candidate': {'sources': {**same, 'core/map.uni': 'b', 'new.py': 'c'}}}
        self.assertEqual(ab.changed_sources(snapshots), ['core/map.uni', 'new.py'])
        snapshots['candidate']['sources']['wasm-runtime.mjs'] = 'y'
        with self.assertRaises(AssertionError):
            ab.changed_sources(snapshots)


class GuestTraceTests(unittest.TestCase):
    record = {'status': 0, 'stdout_base64': 'b2sK', 'consumed_bytes': 1, 'compile_ms': 1.5,
              'instantiate_ms': 0.25, 'guest_ms': 2.5e-1}

    def test_record_is_found_inside_trace_output_and_checked(self):
        trace = ('[function 3: in function 3, considering call #0, case #0, to function 7 (count=9, size=4, '
                 'score=1)... budget=min(4, 9), size 9->13 decided to inline! queueing 0 callee(s)]\n'
                 '[function 3: inlining direct call #0 to function 7]\n'
                 '[function 4: considering call #1, ... not enough inlining budget]\n'
                 + json.dumps(self.record, separators=(',', ':')) + '[function 5: emitted 9 nodes]\n')
        metrics = ab.check_guest(trace, b'x', (0, b'ok\n'), 'test')
        self.assertEqual(metrics['guest_ms'], 0.25)
        counts = {key: trace.count(needle) for key, needle in ab.INLINING.items()}
        self.assertEqual((counts['decided_to_inline'], counts['not_enough_budget'],
                          counts['direct_call_inlined']), (1, 1, 1))
        for wire, expected in ((b'xy', (0, b'ok\n')), (b'x', (1, b'ok\n')), (b'x', (0, b'no\n'))):
            with self.subTest(wire=wire, expected=expected), self.assertRaises(AssertionError):
                ab.check_guest(trace, wire, expected, 'test')
        with self.assertRaises(AssertionError):
            ab.check_guest(trace + trace, b'x', (0, b'ok\n'), 'test')


if __name__ == '__main__':
    unittest.main()
