"""Mocked bounded benchmark orchestration tests for FunctionReuseSession."""
import json
from pathlib import Path
import tempfile
import subprocess
import sys
import textwrap
import unittest
from unittest.mock import patch

from tools.bench import benchmark_semantic_session as bench


def _worker(config, *, measured=False, hits=((0, 0), (2, 2), (1, 1))):
    counters = []
    for index in range(3):
        body_hits, snapshot_hits = hits[index]
        counters.append({'eligible_functions': 2, 'body_hits': body_hits,
                         'snapshot_hits': snapshot_hits,
                         'snapshots_built': 2 - snapshot_hits,
                         'body_checks': 2 - body_hits, 'body_skips': body_hits,
                         'ownership_checks': 2 - body_hits, 'ownership_skips': body_hits})
    samples = []
    for index, scenario in enumerate(bench.QUICK_SCENARIOS):
        sample = {'scenario': scenario, 'duration_ns': index + 10 if measured else None,
                  'sources': {'bench/main.crk': str(index if index != 1 else 0)},
                  'cache_before': None, 'cache_after': None}
        if config['arm'] == 'function-reuse':
            sample['reuse_counters'] = counters[index]
        if config.get('fingerprint_ir', True):
            sample['ir_sha256'] = 'a' * 64
        samples.append(sample)
    modules = 200
    actual = bench.expected_workload_lines(bench.SIZES['medium'], modules)
    return {'phase': 'measured' if measured else 'verified',
            'benchmark_kind': 'function-reuse', 'arm': config['arm'],
            'work_dir': config['work_dir'],
            'workload': {'name': 'medium', 'requested_lines': 50000,
                         'actual_lines': actual, 'modules': modules},
            'compiler': {'revision': 'pinned'}, 'max_entries': None,
            'scenario_order': list(bench.QUICK_SCENARIOS), 'samples': samples,
            'verification_scope': config.get('verification_scope', 'full'),
            'peak_rss': {'value': 100, 'unit': 'KiB',
                         'scope': bench.QUICK_RSS_SCOPE if config.get('verification_scope') == 'preflight-only' else bench.RSS_SCOPE}}


class FunctionReuseBenchmarkTests(unittest.TestCase):
    def test_real_untimed_workers_match_and_report_skipped_work(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'client.py'
            script.write_text(textwrap.dedent('''
                from pathlib import Path
                from tools.bench.benchmark_semantic_session import run_worker
                base = dict(mode='verify', benchmark_kind='function-reuse',
                    work_dir=str(Path(__file__).parent / 'work'),
                    workload=dict(name='small', requested_lines=80, modules=2),
                    scenarios=['cold', 'unchanged', 'leaf-body'], fingerprint_ir=True)
                fresh = run_worker(dict(base, arm='fresh-stable'))
                reused = run_worker(dict(base, arm='function-reuse', reference=fresh))
                cold, warm, edited = [row['reuse_counters'] for row in reused['samples']]
                assert cold['body_hits'] == cold['body_skips'] == 0
                # Replays plus the concrete functions whose rechecks carry over.
                assert warm['body_hits'] == 2 <= warm['body_skips']
                assert edited['body_hits'] == 1 <= edited['body_skips'] < warm['body_skips']
                assert [cold['snapshots_built'], warm['snapshots_built'], edited['snapshots_built']] == [2, 0, 1]
                assert warm['body_checks'] < cold['body_checks']
                assert edited['ownership_checks'] < cold['ownership_checks']
                assert all(row['duration_ns'] is None for row in reused['samples'])
            '''))
            result = subprocess.run([sys.executable, '-I', '-S',
                str(bench.ROOT / 'crank_lang/incremental/compiler_bootstrap.py'), str(script)],
                capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_quick_function_reuse_is_bounded_and_requires_useful_hits(self):
        pins = {'sources': {'compiler.py': 'pinned'}}
        with tempfile.TemporaryDirectory() as temp:
            launched = []
            def fake_launch(dest, config, label, *, deadline=None, clock=bench.time.monotonic):
                launched.append((label, config))
                if config['arm'] == 'function-reuse':
                    item = _worker(config, measured=config['mode'] == 'measure',
                                   hits=((0, 0), (2, 2), (1, 1)))
                else:
                    item = _worker(config, measured=config['mode'] == 'measure')
                return item
            with patch.object(bench, 'pins', return_value=pins), \
                 patch.object(bench, '_require_clean_checkout'), \
                 patch.object(bench, '_launch', side_effect=fake_launch):
                result = bench.quick_function_reuse(temp)
            measured = [(label, config) for label, config in launched if config['mode'] == 'measure']
            self.assertEqual(len(measured), 6)
            self.assertEqual([config['arm'] for _, config in measured],
                             ['function-reuse', 'fresh-stable', 'fresh-stable',
                              'function-reuse', 'function-reuse', 'fresh-stable'])
            self.assertTrue(all(config['fingerprint_ir'] is False for _, config in measured))
            self.assertEqual(result['phase'], 'quick-function-reuse')
            self.assertEqual(result['verification_scope'], 'preflight-only')
            self.assertEqual(len(result['summaries']['paired']), 3)
            self.assertEqual([row['body_hits'] for row in result['summaries']['reuse_counters']], [0, 2, 1])
            for row in result['rounds']:
                for worker in row['workloads']['medium'].values():
                    for sample in worker['samples']:
                        self.assertNotIn('ir_sha256', sample)

    def test_preflight_with_zero_reuse_refuses_timing_and_keeps_incomplete_receipt(self):
        pins = {'sources': {'compiler.py': 'pinned'}}
        with tempfile.TemporaryDirectory() as temp:
            def fake_launch(dest, config, label, *, deadline=None, clock=bench.time.monotonic):
                hits = ((0, 0), (0, 0), (0, 0))
                return _worker(config, hits=hits)
            with patch.object(bench, 'pins', return_value=pins), \
                 patch.object(bench, '_require_clean_checkout'), \
                 patch.object(bench, '_launch', side_effect=fake_launch):
                with self.assertRaisesRegex(ValueError, 'useful body and snapshot hits'):
                    bench.quick_function_reuse(temp)
            partial = json.loads((Path(temp) / 'function-reuse-raw.json').read_text())
            self.assertEqual(partial['phase'], 'incomplete')
            self.assertNotIn('rounds', partial.get('summaries', {}))
            self.assertEqual(partial['rounds'], [])

    def test_shared_deadline_preserves_partial_function_reuse_round(self):
        class Clock:
            now = 0.0
            def __call__(self): return self.now
        clock = Clock()
        pins = {'sources': {'compiler.py': 'pinned'}}
        with tempfile.TemporaryDirectory() as temp:
            def fake_launch(dest, config, label, *, deadline=None, clock=bench.time.monotonic):
                if label.startswith('function-reuse-0-medium-function-reuse'):
                    clock.now = deadline + 1
                elif clock() >= deadline:
                    raise bench.QuickDeadlineExceeded('expired')
                if config['arm'] == 'function-reuse':
                    return _worker(config, measured=config['mode'] == 'measure',
                                   hits=((0, 0), (2, 2), (1, 1)))
                return _worker(config, measured=config['mode'] == 'measure')
            with patch.object(bench, 'pins', return_value=pins), \
                 patch.object(bench, '_require_clean_checkout'), \
                 patch.object(bench, '_launch', side_effect=fake_launch):
                with self.assertRaises(bench.QuickDeadlineExceeded):
                    bench.quick_function_reuse(temp, clock=clock)
            partial = json.loads((Path(temp) / 'function-reuse-raw.json').read_text())
            self.assertEqual(partial['phase'], 'incomplete')
            self.assertNotIn('summaries', partial)
            self.assertEqual(len(partial['rounds']), 1)
            self.assertIn('function-reuse', partial['rounds'][0]['workloads']['medium'])


if __name__ == '__main__':
    unittest.main()
