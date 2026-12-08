"""Focused verification and fail-closed orchestration for quick emitted C."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

import benchmark_semantic_session as bench


ROOT = Path(__file__).resolve().parents[1]


def emitted_receipt(config, *, measured=False, hits=(0, 2, 1)):
    samples = []
    for index, scenario in enumerate(bench.QUICK_SCENARIOS):
        sample = {
            'scenario': scenario,
            'duration_ns': index + 10 if measured else None,
            'sources': {'bench/main.uni': str(index if index != 1 else 0)},
            'emission_counters': {
                'bodies_emitted': 404 - (hits[index] if config['arm'] == 'emitted-c' else 0),
                'bodies_reused': hits[index] if config['arm'] == 'emitted-c' else 0,
            },
        }
        if config.get('verification_scope') != 'preflight-only':
            sample['ir_sha256'] = 'a' * 64
            sample['emitted_bundle_sha256'] = 'b' * 64
        if config['arm'] == 'emitted-c':
            sample['reuse_counters'] = {
                'eligible_bodies_emitted': 2 - hits[index],
                'reused_bodies': hits[index],
            }
        samples.append(sample)
    workload = config.get('workload') or bench.emitted_c_workload('standard-50k')
    actual = bench.expected_workload_lines(workload['requested_lines'], workload['modules'])
    return {
        'phase': 'measured' if measured else 'verified',
        'benchmark_kind': 'emitted-c', 'arm': config['arm'],
        'work_dir': config['work_dir'],
        'workload': {**workload, 'actual_lines': actual},
        'compiler': {'revision': 'pinned'},
        'scenario_order': list(bench.QUICK_SCENARIOS),
        'samples': samples,
        'verification_scope': config.get('verification_scope', 'full'),
        'peak_rss': {'value': config.get('fake_peak_rss', 100), 'unit': 'KiB',
                     'scope': bench.EMITTED_C_RSS_SCOPE},
    }


class EmittedCComparisonTests(unittest.TestCase):
    def test_workload_line_formula_matches_generator_metadata(self):
        import benchmark_scalability as scaling
        with tempfile.TemporaryDirectory() as temp:
            for requested, modules in ((120, 2), (500, 3), (1300, 4)):
                workload = scaling.generate_workload(
                    Path(temp) / f'{requested}-{modules}', 'small',
                    lines=requested, modules=modules)
                self.assertEqual(
                    bench.expected_workload_lines(requested, modules), workload.lines)

    def test_exact_generator_worker_matches_full_ir_and_emitted_bundle(self):
        self.assertTrue(hasattr(bench, 'run_emitted_c_worker'))
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'client.py'
            script.write_text(textwrap.dedent('''
                from pathlib import Path
                from benchmark_semantic_session import run_worker, QUICK_SCENARIOS
                base = dict(mode='verify', benchmark_kind='emitted-c',
                    work_dir=str(Path(__file__).parent / 'work'),
                    workload=dict(name='small', requested_lines=120, modules=2),
                    scenarios=list(QUICK_SCENARIOS), fingerprint_ir=True)
                fresh = run_worker(dict(base, arm='fresh-stable'))
                reused = run_worker(dict(base, arm='emitted-c', reference=fresh))
                counters = [sample['reuse_counters'] for sample in reused['samples']]
                assert counters[0]['reused_bodies'] == 0
                assert counters[1]['reused_bodies'] > 0
                assert counters[2]['reused_bodies'] > 0
                assert counters[0]['eligible_bodies_emitted'] > 0
                for actual, expected in zip(reused['samples'], fresh['samples']):
                    assert actual['ir_sha256'] == expected['ir_sha256']
                    assert actual['emitted_bundle_sha256'] == expected['emitted_bundle_sha256']
            '''))
            result = subprocess.run(
                [sys.executable, '-I', '-S', str(ROOT / 'semantic_session.py'), str(script)],
                capture_output=True, text=True, timeout=90)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_driver_success_renders_rss_and_rejects_timed_preflight_substitution(self):
        import copy
        pins = {'sources': {'compiler.py': 'pinned'}}
        with tempfile.TemporaryDirectory() as temp:
            calls = []
            def fake_launch(dest, config, label, *, deadline=None, clock=bench.time.monotonic):
                calls.append((label, config))
                item = emitted_receipt(config, measured=config['mode'] == 'measure')
                if config['mode'] == 'measure':
                    round_index = int(label.split('-')[2])
                    item['peak_rss']['value'] = (
                        101 + round_index if config['arm'] == 'emitted-c'
                        else 201 + round_index)
                return item
            with patch.object(bench, 'pins', return_value=pins), \
                 patch.object(bench, '_require_clean_checkout'), \
                 patch.object(bench, '_launch', side_effect=fake_launch):
                report = bench.quick_emitted_c(temp)
            self.assertEqual(report['phase'], 'quick-emitted-c')
            measured = [(label, config) for label, config in calls
                        if config['mode'] == 'measure']
            self.assertEqual(len(measured), 6)
            self.assertEqual([config['arm'] for _, config in measured],
                             ['emitted-c', 'fresh-stable', 'fresh-stable',
                              'emitted-c', 'emitted-c', 'fresh-stable'])
            self.assertTrue(all(config['fingerprint_ir'] is False for _, config in measured))
            markdown = (Path(temp) / 'emitted-c-report.md').read_text()
            self.assertIn('| emitted-c | 102 [101–103] |', markdown)
            self.assertIn('| fresh-stable | 202 [201–203] |', markdown)
            substituted = copy.deepcopy(report['verification'])
            record = substituted['workloads']['medium']
            record['phase'] = 'measured'
            record['verification_scope'] = 'preflight-only'
            for sample in record['samples']:
                sample['duration_ns'] = 1
                sample.pop('ir_sha256', None)
                sample.pop('emitted_bundle_sha256', None)
            self.assertFalse(bench._emitted_c_preflight_valid(substituted, Path(temp), pins))

    def test_hosted_profiles_are_pinned_across_all_workers_and_preflight_reuse(self):
        pins = {'sources': {'compiler.py': 'pinned'}}
        for profile, lines, modules in (('hosted-10k', 10_000, 40),
                                         ('hosted-100k', 100_000, 400)):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as temp:
                calls = []
                def fake_launch(dest, config, label, *, deadline=None, clock=bench.time.monotonic):
                    calls.append((label, config))
                    return emitted_receipt(config, measured=config['mode'] == 'measure')

                with patch.object(bench, 'pins', return_value=pins), \
                     patch.object(bench, '_require_clean_checkout'), \
                     patch.object(bench, '_launch', side_effect=fake_launch):
                    report = bench.quick_emitted_c(temp, workload_profile=profile)
                rounds = 1 if profile == 'hosted-100k' else 3
                self.assertEqual(len(calls), 2 + 2 * rounds)
                self.assertEqual(report['workload_profile'], profile)
                self.assertEqual(len(report['rounds']), rounds)
                self.assertEqual(report['deadline_seconds'], 300)
                if rounds == 1:
                    self.assertIn('One exploratory paired round only', bench._render_emitted_c(report))
                    with self.assertRaisesRegex(ValueError, '1 complete paired rounds'):
                        bench._emitted_c_summary({**report, 'rounds': report['rounds'] * 2})
                for label, config in calls:
                    self.assertEqual(config['workload'], {
                        'name': profile, 'requested_lines': lines, 'modules': modules})
                    self.assertEqual(config['work_dir'], str(Path(temp) / profile / 'work'))
                reused_preflight = report['verification']

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'emitted-c-verification.json'
            path.write_text(json.dumps(reused_preflight))
            calls = []
            with patch.object(bench, 'pins', return_value=pins), \
                 patch.object(bench, '_require_clean_checkout'), \
                 patch.object(bench, '_launch', side_effect=lambda *a, **k: calls.append((a, k))):
                with self.assertRaisesRegex(ValueError, 'different workload profile'):
                    bench.quick_emitted_c(temp, workload_profile='standard-50k')
            self.assertEqual(calls, [])

    def test_mocked_driver_requires_useful_hits_and_preserves_partial_deadline_receipt(self):
        self.assertTrue(hasattr(bench, 'quick_emitted_c'))
        pins = {'sources': {'compiler.py': 'pinned'}}
        with tempfile.TemporaryDirectory() as temp:
            def no_hits(dest, config, label, *, deadline=None, clock=bench.time.monotonic):
                return emitted_receipt(config, hits=(0, 0, 0))
            with patch.object(bench, 'pins', return_value=pins), \
                 patch.object(bench, '_require_clean_checkout'), \
                 patch.object(bench, '_launch', side_effect=no_hits):
                with self.assertRaisesRegex(ValueError, 'useful body reuse'):
                    bench.quick_emitted_c(temp)
            partial = json.loads((Path(temp) / 'emitted-c-raw.json').read_text())
            self.assertEqual(partial['phase'], 'incomplete')
            self.assertNotIn('rounds', partial.get('summaries', {}))
            self.assertEqual(partial['rounds'], [])

        class Clock:
            now = 0.0
            def __call__(self): return self.now
        clock = Clock()
        with tempfile.TemporaryDirectory() as temp:
            def expire_after_first_worker(dest, config, label, *, deadline=None,
                                          clock=bench.time.monotonic):
                if label.startswith('emitted-c-0-medium-emitted-c'):
                    clock.now = deadline + 1
                elif clock() >= deadline:
                    raise bench.QuickDeadlineExceeded('expired')
                return emitted_receipt(config, measured=config['mode'] == 'measure')
            with patch.object(bench, 'pins', return_value=pins), \
                 patch.object(bench, '_require_clean_checkout'), \
                 patch.object(bench, '_launch', side_effect=expire_after_first_worker):
                with self.assertRaises(bench.QuickDeadlineExceeded):
                    bench.quick_emitted_c(temp, clock=clock)
            partial = json.loads((Path(temp) / 'emitted-c-raw.json').read_text())
            self.assertEqual(partial['phase'], 'incomplete')
            self.assertNotIn('summaries', partial)
            self.assertEqual(len(partial['rounds']), 1)
            self.assertIn('emitted-c', partial['rounds'][0]['workloads']['medium'])

    def test_mocked_child_timeout_is_incomplete_and_existing_modes_remain(self):
        self.assertTrue(callable(bench.quick_emitted_c))
        self.assertTrue(callable(bench.quick))
        self.assertTrue(callable(bench.quick_function_reuse))
        with tempfile.TemporaryDirectory() as temp, \
             patch.object(bench, 'quick') as old_quick, \
             patch.object(bench, 'quick_function_reuse') as old_reuse:
            bench.main(['quick', '--output-dir', temp])
            bench.main(['quick-function-reuse', '--output-dir', temp])
            old_quick.assert_called_once()
            old_reuse.assert_called_once()
        class Child:
            returncode = -9
            killed = False
            def communicate(self, timeout=None):
                if timeout is not None:
                    raise subprocess.TimeoutExpired('worker', timeout,
                                                    output='partial out', stderr='partial err')
                return 'partial out', 'partial err'
            def kill(self): self.killed = True
        child = Child()
        with tempfile.TemporaryDirectory() as temp, \
             patch.object(bench.subprocess, 'Popen', return_value=child):
            with self.assertRaises(bench.QuickDeadlineExceeded):
                bench._launch(Path(temp), {'mode': 'measure', 'arm': 'emitted-c',
                                           'benchmark_kind': 'emitted-c'}, 'timeout',
                              deadline=5, clock=lambda: 1)
            self.assertTrue(child.killed)
            response = json.loads((Path(temp) / 'timeout.json').read_text())
            self.assertEqual(response['phase'], 'incomplete')
            self.assertEqual(response['stdout'], 'partial out')
            self.assertEqual(response['stderr'], 'partial err')


if __name__ == '__main__':
    unittest.main()
