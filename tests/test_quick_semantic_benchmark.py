"""Mocked orchestration tests for the bounded quick benchmark path."""
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from tools.bench import benchmark_semantic_session as bench


def receipt(config, *, measured=False):
    arm = config['arm']
    scenarios = list(config.get('scenarios', bench.SCENARIOS))
    samples = []
    for index, scenario in enumerate(scenarios):
        row = {'scenario': scenario, 'duration_ns': index + 10 if measured else None,
               'sources': {'module.crk': str(index if index != 1 else 0)}}
        if arm == 'session':
            row['cache_before'] = {'hits': 1 if index >= 2 else 0,
                                   'misses': 1 if index >= 1 else 0, 'size': 0 if index == 0 else 1}
            row['cache_after'] = {'hits': 1 if index >= 1 else 0,
                                  'misses': 1 if index < 2 else index, 'size': 1}
        else:
            row['cache_before'] = row['cache_after'] = None
        if config.get('fingerprint_ir', True):
            row['ir_sha256'] = 'a' * 64
        samples.append(row)
    return {'phase': 'measured' if measured else 'verified', 'arm': arm,
            'work_dir': config['work_dir'],
            'workload': {'name': 'medium', 'requested_lines': 50000,
                         'actual_lines': bench.expected_workload_lines(50000, 200), 'modules': 200},
            'compiler': {'revision': 'fake'}, 'max_entries': 1 if arm == 'session' else None,
            'scenario_order': scenarios, 'samples': samples,
            'verification_scope': config.get('verification_scope', 'full'),
            'peak_rss': {'value': 100, 'unit': 'KiB',
                         'scope': bench.QUICK_RSS_SCOPE if config.get('verification_scope') == 'preflight-only' else bench.RSS_SCOPE}}


class QuickBenchmarkTests(unittest.TestCase):
    def setUp(self):
        self.pins = {'sources': {'compiler.py': 'abc'}}

    def test_deadline_is_finite_and_capped_at_five_minutes(self):
        for value in (0, float('nan'), float('inf'), 301):
            with self.subTest(value=value), self.assertRaises(ValueError):
                bench.quick('/tmp/unused-quick-benchmark', deadline_seconds=value)

    def test_quick_runs_three_paired_rounds_without_timed_fingerprints(self):
        with self.subTest('orchestration'):
            import tempfile
            with tempfile.TemporaryDirectory() as tmp:
                calls = []
                refs = {}
                def fake_launch(dest, config, label, *, deadline=None, clock=bench.time.monotonic):
                    calls.append((label, config))
                    item = receipt(config, measured=config['mode'] == 'measure')
                    if config['mode'] == 'verify' and config['arm'] == 'fresh':
                        refs['fresh'] = item
                    if config['arm'] == 'session' and 'reference' not in config:
                        refs['session'] = item
                    return item
                with patch.object(bench, 'pins', return_value=self.pins), \
                     patch.object(bench, '_require_clean_checkout'), \
                     patch.object(bench, '_launch', side_effect=fake_launch):
                    result = bench.quick(tmp)
                measured = [(label, config) for label, config in calls if config['mode'] == 'measure']
                self.assertEqual(len(measured), 6)
                self.assertEqual([config['arm'] for _, config in measured],
                                 ['session', 'fresh', 'fresh', 'session', 'session', 'fresh'])
                self.assertTrue(all(config['scenarios'] == list(bench.QUICK_SCENARIOS) for _, config in measured))
                self.assertTrue(all(config['fingerprint_ir'] is False for _, config in measured))
                self.assertEqual(result['verification_scope'], 'preflight-only')
                self.assertEqual(result['phase'], 'quick')
                for row in result['rounds']:
                    for worker in row['workloads']['medium'].values():
                        self.assertTrue(all('ir_sha256' not in sample for sample in worker['samples']))
                self.assertEqual(len(result['summaries']['paired']), 3)

    def test_deadline_failure_keeps_partial_receipts_without_summary(self):
        import tempfile
        class FakeClock:
            now = 0.0
            def __call__(self): return self.now
        clock = FakeClock()
        with tempfile.TemporaryDirectory() as tmp:
            def fake_launch(dest, config, label, *, deadline=None, clock=bench.time.monotonic):
                if label.startswith('quick-0-medium-session'):
                    clock.now = deadline + 1
                elif clock() >= deadline:
                    raise bench.QuickDeadlineExceeded('expired')
                return receipt(config, measured=config['mode'] == 'measure')
            with patch.object(bench, 'pins', return_value=self.pins), \
                 patch.object(bench, '_require_clean_checkout'), \
                 patch.object(bench, '_launch', side_effect=fake_launch):
                with self.assertRaises(bench.QuickDeadlineExceeded):
                    bench.quick(tmp, clock=clock)
            partial = json.loads((Path(tmp) / 'raw.json').read_text())
            self.assertEqual(partial['phase'], 'incomplete')
            self.assertNotIn('summaries', partial)
            self.assertEqual(len(partial['rounds']), 1)
            self.assertIn('session', partial['rounds'][0]['workloads']['medium'])

    def test_launch_kills_child_and_persists_timeout_logs(self):
        import tempfile
        class Child:
            returncode = -9
            killed = False
            def communicate(self, timeout=None):
                if timeout is not None:
                    raise subprocess.TimeoutExpired('worker', timeout, output='partial out', stderr='partial err')
                return 'partial out', 'partial err'
            def kill(self): self.killed = True
        child = Child()
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(bench.subprocess, 'Popen', return_value=child):
            with self.assertRaises(bench.QuickDeadlineExceeded):
                bench._launch(Path(tmp), {'mode': 'measure', 'arm': 'fresh'}, 'timeout',
                              deadline=5, clock=lambda: 1)
            self.assertTrue(child.killed)
            response = json.loads((Path(tmp) / 'timeout.json').read_text())
            self.assertEqual(response['phase'], 'incomplete')
            self.assertEqual(response['stdout'], 'partial out')
            self.assertEqual(response['stderr'], 'partial err')


if __name__ == '__main__':
    unittest.main()
