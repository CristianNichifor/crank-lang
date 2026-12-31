"""Synthetic compiler cost pairs. No builds or hardware counters."""
from contextlib import nullcontext
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.profiling import wasm_pruning_pairs as pairs


COUNTS = dict(recorded=7, reused=3, fallback=4)
REFERENCE = dict(sha256='abc', compact_pruning=dict(counts=COUNTS))


def sample(name, mode, arm, count):
    row = dict(sha256='abc')
    if arm == 'compact':
        row['records'] = dict(COUNTS, unused=4)
    if count is None:
        row.update(wall_ns=100 if arm == 'control' else 80, peak_rss_kib=500 if arm == 'control' else 550)
    else:
        row.update(instructions=120 if arm == 'control' else 108)
    return row


class PruningPairs(unittest.TestCase):
    def test_orders_ratios_and_counter_separation(self):
        with patch.object(pairs, 'sample', side_effect=sample) as run:
            result = pairs.measure('sort', 'plain', REFERENCE, 'perf_event_open', object())
        self.assertEqual([call.args[2] for call in run.call_args_list],
                         ['control', 'compact', 'compact', 'control'] * 3)
        self.assertEqual(result['median_paired_ratio'], dict(wall_ns=.8, peak_rss_kib=1.1))
        self.assertEqual(result['instructions']['median_paired_ratio'], .9)
        self.assertEqual(result['records']['unused'], 4)
        self.assertNotIn('wall_ns', result['instructions']['rounds'][0]['control'])
        self.assertNotIn('instructions', result['rounds'][0]['compact'])

    def test_cachegrind_covers_log_summary_in_both_orders_and_missing_is_explicit(self):
        with patch.object(pairs, 'sample', side_effect=sample):
            for mode, first in zip(pairs.MODES, pairs.ARMS, strict=True):
                result = pairs.measure('log-summary', mode, REFERENCE, 'valgrind', object())
                first_pair, = result['instructions']['rounds']
                self.assertEqual(first_pair['order'][0], first)
            other = pairs.measure('sort', 'plain', REFERENCE, 'valgrind', object())
            self.assertIn('unavailable', other['instructions'])
            with patch.object(pairs.bench_changed, 'choose_counter', side_effect=SystemExit('no counter')):
                report = pairs.compare(dict(format='crank.wasm-compiler-work.v1', workloads={
                    w: dict.fromkeys(pairs.MODES, REFERENCE) for w in pairs.PARENT_WORKLOADS}))
            self.assertEqual(pairs.summary(report).count('no counter'), 8)

    def test_rejects_changed_module_or_coverage_in_any_arm(self):
        for bad in ('control', 'compact', 'counted', 'records'):
            def fake(name, mode, arm, count):
                row = sample(name, mode, arm, count)
                if bad == arm or (bad == 'counted' and count is not None):
                    row['sha256'] = 'changed'
                if bad == 'records' and arm == 'compact':
                    row['records']['unused'] += 1
                return row
            with (self.subTest(bad=bad), patch.object(pairs, 'sample', side_effect=fake),
                  self.assertRaisesRegex(ValueError, 'module differs|coverage changed')):
                pairs.measure('sort', 'plain', REFERENCE, 'perf_event_open', object())

    def test_worker_measures_entire_build_and_only_trial_collects_records(self):
        resource = SimpleNamespace(RUSAGE_SELF=0, getrusage=lambda _: SimpleNamespace(ru_maxrss=123))
        with (patch.dict(sys.modules, resource=resource), patch.object(pairs.wasm_code, '_DECODED', {}),
              patch.object(pairs, 'perf_counter_ns', side_effect=[10, 30, 32, 60]),
              patch.object(pairs, 'compact_calls', return_value=nullcontext(COUNTS)) as trial,
              patch.object(pairs.wasm_budgets, 'build_direct', return_value=b'wasm') as emit):
            control = pairs.worker('sort', 'plain', 'control')
            candidate = pairs.worker('sort', 'trap_reports', 'compact')
        trial.assert_called_once()
        self.assertEqual([c.kwargs['trap_reports'] for c in emit.call_args_list], [False, True])
        self.assertEqual(control['wall_ns'], 20)
        self.assertEqual(candidate['wall_ns'], 28)
        self.assertEqual(candidate['peak_rss_kib'], 123)
        self.assertEqual(candidate['sha256'], sha256(b'wasm').hexdigest())
        self.assertNotIn('records', control)
        self.assertEqual(candidate['records'], dict(COUNTS, unused=4))

    def test_counted_sample_checks_receipt_without_reporting_instrumented_timing(self):
        def count(argv, cwd):
            self.assertEqual(argv[-5:-2], ['sort', 'plain', 'control'])
            Path(argv[-1]).write_text(json.dumps(dict(sha256='xyz', wall_ns=10, peak_rss_kib=100)))
            return 25
        row = pairs.sample('sort', 'plain', 'control', count)
        self.assertEqual(row, dict(sha256='xyz', instructions=25))
        with self.assertRaisesRegex(ValueError, 'no instructions'):
            pairs.sample('sort', 'plain', 'control', lambda *_: 0)

    def test_only_manual_dispatch_with_fixed_hash_seed(self):
        with (patch.dict(os.environ, GITHUB_ACTIONS='true', GITHUB_EVENT_NAME='pull_request', PYTHONHASHSEED='0'),
              patch.object(sys, 'argv', ['pairs', '--reference', 'a', '--output', 'b']),
              patch('sys.stderr'), self.assertRaises(SystemExit)):
            pairs.main()
        workflow = (pairs.programs.ROOT / '.github/workflows/wasm-application-evidence.yml').read_text()
        step = workflow.split('Compare compiler costs with and without compact pruning')[1].split('- uses:')[0]
        self.assertIn("if: github.event_name == 'workflow_dispatch' && inputs.compiler_work", step)
        self.assertIn("PYTHONHASHSEED: '0'", step)
        self.assertIn('pruning-pairs.json', step)
