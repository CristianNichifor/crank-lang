"""Focused verification and fail-closed orchestration for quick emitted C."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from tools.bench import benchmark_semantic_session as bench


ROOT = Path(__file__).resolve().parents[1]


def emitted_receipt(config, *, measured=False, hits=(0, 2, 1)):
    samples = []
    scenarios = tuple(config.get('scenarios', bench.QUICK_SCENARIOS))
    artifact_only = config.get('benchmark_kind') == bench.EMITTED_C_ARTIFACT_KIND
    candidate_arm = (bench.EMITTED_C_ARTIFACT_ARM if artifact_only else 'emitted-c')
    for index, scenario in enumerate(bench.QUICK_SCENARIOS):
        sample = {
            'scenario': scenario,
            'duration_ns': index + 10 if measured else None,
            'sources': {'worker0.crk': str(index if index != 1 else 0)},
        }
        if not (artifact_only and config['arm'] == candidate_arm):
            sample['emission_counters'] = {
                'bodies_emitted': 404 - (hits[index] if config['arm'] == candidate_arm else 0),
                'bodies_reused': hits[index] if config['arm'] == candidate_arm else 0,
            }
        if artifact_only and config['arm'] == candidate_arm:
            if config.get('verification_scope') != 'preflight-only':
                sample['emitted_bundle_sha256'] = 'b' * 64
        elif config.get('verification_scope') != 'preflight-only':
            sample['ir_sha256'] = 'a' * 64
            sample['emitted_bundle_sha256'] = 'b' * 64
        if config['arm'] == candidate_arm:
            sample['reuse_counters'] = {
                'eligible_bodies_emitted': 2 - hits[index],
                'reused_bodies': hits[index],
            }
        samples.append(sample)
    workload = config.get('workload') or bench.emitted_c_workload('standard-50k')
    actual = bench.expected_workload_lines(workload['requested_lines'], workload['modules'])
    receipt = {
        'phase': 'measured' if measured else 'verified',
        'benchmark_kind': (bench.EMITTED_C_ARTIFACT_KIND if artifact_only else 'emitted-c'),
        'arm': config['arm'],
        'work_dir': config['work_dir'],
        'workload': {**workload, 'actual_lines': actual},
        'compiler': {'revision': 'pinned'},
        'scenario_order': list(scenarios),
        'samples': [sample for sample in samples if sample['scenario'] in scenarios],
        'verification_scope': config.get('verification_scope', 'full'),
        'peak_rss': {'value': config.get('fake_peak_rss', 100), 'unit': 'KiB',
                     'scope': (bench.EMITTED_C_ARTIFACT_RSS_SCOPE if artifact_only
                               else bench.EMITTED_C_RSS_SCOPE)},
    }
    if artifact_only:
        receipt['format'] = bench.EMITTED_C_ARTIFACT_FORMAT
        if config['arm'] == candidate_arm:
            receipt['candidate_coverage'] = 'complete-emitted-bundle'
    if len(scenarios) == 1:
        receipt['setup'] = []
        if config['arm'] == candidate_arm and scenarios != ('cold',):
            seed = {**samples[0], 'duration_ns': None}
            seed.pop('ir_sha256', None)
            seed.pop('emitted_bundle_sha256', None)
            if artifact_only:
                seed.pop('emission_counters', None)
            receipt['setup'].append(seed)
    return receipt


class EmittedCComparisonTests(unittest.TestCase):
    def test_workload_line_formula_matches_generator_metadata(self):
        from tools.bench import benchmark_scalability as scaling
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
                from tools.bench.benchmark_semantic_session import run_worker, QUICK_SCENARIOS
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
                [sys.executable, '-I', '-S', str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'), str(script)],
                capture_output=True, text=True, timeout=90)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_artifact_only_worker_matches_full_fresh_bundle_without_ir_claim(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'client.py'
            script.write_text(textwrap.dedent('''
                from pathlib import Path
                from unittest.mock import patch
                from tools.bench.benchmark_semantic_session import run_worker, QUICK_SCENARIOS, EMITTED_C_ARTIFACT_KIND, EMITTED_C_ARTIFACT_ARM
                from crank_lang.backends.c.emitted_c import CEmissionSession
                from crank_lang.ir.immutable_ir import _CheckedGeneration
                base = dict(mode='verify', benchmark_kind=EMITTED_C_ARTIFACT_KIND,
                    work_dir=str(Path(__file__).parent / 'work'),
                    workload=dict(name='small', requested_lines=120, modules=2),
                    scenarios=list(QUICK_SCENARIOS), fingerprint_ir=True)
                fresh = run_worker(dict(base, arm='fresh-stable'))
                with patch.object(CEmissionSession, 'compile',
                                  side_effect=AssertionError('artifact worker used compile()')), \\
                     patch.object(_CheckedGeneration, '__init__',
                                  side_effect=AssertionError('artifact worker captured a final snapshot')):
                    emitted = run_worker(dict(base, arm=EMITTED_C_ARTIFACT_ARM, reference=fresh))
                assert emitted['candidate_coverage'] == 'complete-emitted-bundle'
                assert 'ir_sha256' not in emitted['samples'][0]
                assert emitted['samples'][0]['emitted_bundle_sha256'] == fresh['samples'][0]['emitted_bundle_sha256']
                counters = [sample['reuse_counters'] for sample in emitted['samples']]
                assert counters[0]['reused_bodies'] == 0
                assert counters[1]['reused_bodies'] > 0
                assert counters[2]['reused_bodies'] > 0
                assert counters[0]['eligible_bodies_emitted'] > 0
                assert 'emission_counters' not in emitted['samples'][0]
            '''))
            result = subprocess.run(
                [sys.executable, '-I', '-S', str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'), str(script)],
                capture_output=True, text=True, timeout=90)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_emit_path_has_no_final_snapshot_capture_and_warms_c_fragments(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'client.py'
            script.write_text(textwrap.dedent('''
                from pathlib import Path
                from crank_lang.backends.c.emitted_c import CEmissionSession
                path = Path(__file__).with_name('main.crk')
                path.write_text('fn leaf(x:i32)->i32 { return x+1 }\\n'
                                'fn main()->i32 { return leaf(40) }\\n')
                session = CEmissionSession()
                cold = session.emit(path)
                assert not hasattr(cold, 'ir')
                assert session._functions._entries
                assert all(entry.final is None for entry in session._functions._entries.values())
                assert cold.body_hits == 0
                warm = session.emit(path)
                assert warm.body_hits > 0
                assert all(entry.final is None for entry in session._functions._entries.values())
                session.close()
            '''))
            result = subprocess.run(
                [sys.executable, '-I', '-S', str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'), str(script)],
                capture_output=True, text=True, timeout=90)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_exact_split_worker_cache_seeding_and_mock_clock_boundaries(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'client.py'
            script.write_text(textwrap.dedent('''
                import json
                import sys
                from pathlib import Path
                from unittest.mock import patch
                from tools.bench.benchmark_semantic_session import run_worker
                scenario, phase = sys.argv[1:]
                root = Path(__file__).parent
                receipt = root / 'receipt.json'
                base = dict(mode='verify', benchmark_kind='emitted-c',
                    work_dir=str(root / 'work'), scenarios=[scenario],
                    workload=dict(name='small', requested_lines=120, modules=2))
                if phase == 'verify':
                    expected = run_worker(dict(base, arm='fresh-stable'))
                    actual = run_worker(dict(base, arm='emitted-c', reference=expected))
                    assert expected['setup'] == []
                    assert [row['scenario'] for row in actual['samples']] == [scenario]
                    assert [row['scenario'] for row in actual['setup']] == ([] if scenario == 'cold' else ['cold'])
                    receipt.write_text(json.dumps((expected, actual['setup'])))
                else:
                    expected, setup = json.loads(receipt.read_text())
                    measured_config = dict(base, arm='emitted-c', reference=expected, mode='measure',
                                           fingerprint_ir=False, verification_scope='preflight-only',
                                           reference_setup=setup)
                    with patch('tools.bench.benchmark_semantic_session.time.perf_counter_ns', side_effect=[100, 200]) as clock:
                        timed = run_worker(measured_config)
                    assert clock.call_count == 2
                    assert timed['samples'][0]['duration_ns'] == 100
                    assert 'ir_sha256' not in timed['samples'][0]
                    assert timed['setup'] == setup
            '''))
            for scenario in bench.QUICK_SCENARIOS:
                for phase in ('verify', 'measure'):
                    with self.subTest(scenario=scenario, phase=phase):
                        result = subprocess.run(
                            [sys.executable, '-I', '-S', str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'),
                             str(script), scenario, phase], capture_output=True, text=True, timeout=90)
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
            markdown = (Path(temp) / 'emitted-c-report.md').read_text(encoding='utf-8')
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

    def test_artifact_driver_has_distinct_receipts_exact_preflight_and_cap(self):
        pins = {'sources': {'compiler.py': 'pinned'}}
        with tempfile.TemporaryDirectory() as temp:
            calls = []

            def fake_launch(dest, config, label, *, deadline=None, clock=bench.time.monotonic):
                calls.append((label, config, deadline))
                return emitted_receipt(config, measured=config['mode'] == 'measure')

            with patch.object(bench, 'pins', return_value=pins), \
                 patch.object(bench, '_require_clean_checkout'), \
                 patch.object(bench, '_launch', side_effect=fake_launch):
                report = bench.quick_emitted_c_artifact(
                    temp, workload_profile='hosted-100k', scenario='cold', clock=lambda: 1.0)
            self.assertEqual(report['phase'], 'quick-emitted-c-artifact')
            self.assertEqual(report['format'], bench.EMITTED_C_ARTIFACT_FORMAT)
            self.assertEqual(report['deadline_seconds'], 300)
            self.assertEqual([deadline for _, _, deadline in calls], [301.0] * 4)
            self.assertEqual([config['mode'] for _, config, _ in calls],
                             ['verify', 'verify', 'measure', 'measure'])
            self.assertEqual([config['arm'] for _, config, _ in calls],
                             ['fresh-stable', bench.EMITTED_C_ARTIFACT_ARM,
                              bench.EMITTED_C_ARTIFACT_ARM, 'fresh-stable'])
            self.assertTrue(all(config['benchmark_kind'] == bench.EMITTED_C_ARTIFACT_KIND
                                for _, config, _ in calls))
            candidate = report['verification']['emitted_c_checks']['medium']
            self.assertEqual(candidate['candidate_coverage'], 'complete-emitted-bundle')
            self.assertNotIn('ir_sha256', candidate['samples'][0])
            self.assertIn('emitted_bundle_sha256', report['verification']['workloads']['medium']['samples'][0])
            self.assertFalse((Path(temp) / 'emitted-c-verification.json').exists())
            self.assertTrue((Path(temp) / 'emitted-c-artifact-verification.json').exists())
            markdown = (Path(temp) / 'emitted-c-artifact-report.md').read_text(encoding='utf-8')
            self.assertIn('CEmissionSession.emit()', markdown)
            self.assertIn('makes no IR fingerprint claim', markdown)
            self.assertIn('One exploratory paired round only', markdown)

            self.assertFalse(bench._emitted_c_preflight_valid(
                report['verification'], Path(temp), pins, scenario='cold'))
            self.assertFalse(bench._emitted_c_artifact_preflight_valid(
                {'format': bench.FORMAT, 'phase': 'verify-emitted-c',
                 'benchmark_kind': 'emitted-c'}, Path(temp), pins, scenario='cold'))

            with patch.object(bench, 'pins', return_value=pins), \
                 patch.object(bench, '_require_clean_checkout'), \
                 patch.object(bench, '_launch', side_effect=fake_launch):
                historical = bench.quick_emitted_c(temp)
            self.assertFalse(bench._emitted_c_artifact_preflight_valid(
                historical['verification'], Path(temp), pins))

    def test_artifact_preflight_rejects_incomplete_candidate_bundle(self):
        pins = {'sources': {'compiler.py': 'pinned'}}
        with tempfile.TemporaryDirectory() as temp:
            with patch.object(bench, 'pins', return_value=pins), \
                 patch.object(bench, '_require_clean_checkout'), \
                 patch.object(bench, '_launch', side_effect=lambda dest, config, label, **kwargs:
                              emitted_receipt(config, measured=config['mode'] == 'measure')):
                report = bench.quick_emitted_c_artifact(temp)
            candidate = report['verification']['emitted_c_checks']['medium']
            candidate['samples'][0]['emitted_bundle_sha256'] = 'c' * 64
            self.assertFalse(bench._emitted_c_artifact_preflight_valid(
                report['verification'], Path(temp), pins))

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
                    self.assertTrue(all(row['pairs'] == 1 for row in report['summaries']['paired']))
                    self.assertIn('One exploratory paired round only', bench._render_emitted_c(report))
                    with self.assertRaisesRegex(ValueError, '1 complete paired rounds'):
                        bench._emitted_c_summary({**report, 'rounds': report['rounds'] * 2})
                for label, config in calls:
                    self.assertEqual(config['workload'], {
                        'name': profile, 'requested_lines': lines, 'modules': modules})
                    self.assertEqual(config['work_dir'], str(Path(temp).resolve() / profile / 'work'))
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

    def test_split_scenario_preflight_pair_and_failure_guards(self):
        pins = {'sources': {'compiler.py': 'pinned'}}
        for scenario in bench.QUICK_SCENARIOS:
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as temp:
                calls = []
                def fake_launch(dest, config, label, *, deadline=None, clock=bench.time.monotonic):
                    calls.append((config, deadline))
                    return emitted_receipt(config, measured=config['mode'] == 'measure')
                with patch.object(bench, 'pins', return_value=pins), \
                     patch.object(bench, '_require_clean_checkout'), \
                     patch.object(bench, '_launch', side_effect=fake_launch):
                    report = bench.quick_emitted_c(temp, workload_profile='hosted-100k', scenario=scenario,
                                                   clock=lambda: 1.0)
                self.assertEqual(report['scenario_order'], [scenario])
                self.assertEqual(report['scenario'], scenario)
                self.assertEqual([deadline for _, deadline in calls], [301.0] * 4)
                self.assertEqual([config['mode'] for config, _ in calls], ['verify'] * 2 + ['measure'] * 2)
                self.assertEqual([config['scenarios'] for config, _ in calls], [[scenario]] * 4)
                self.assertEqual([row['pairs'] for row in report['summaries']['paired']], [1])
                preflight = report['verification']
                self.assertFalse(bench._emitted_c_preflight_valid(preflight, Path(temp), pins))
                self.assertTrue(bench._emitted_c_preflight_valid(preflight, Path(temp), pins, scenario=scenario))
                cache = report['rounds'][0]['workloads']['medium']['emitted-c']
                cache['samples'][0]['emission_counters']['bodies_emitted'] += 1
                with self.assertRaisesRegex(ValueError, 'body counts disagree|number of bodies'):
                    bench._emitted_c_summary(report)
                cache['samples'][0]['emission_counters']['bodies_emitted'] -= 2
                cache['samples'][0]['emission_counters']['bodies_reused'] += 1
                cache['samples'][0]['reuse_counters']['eligible_bodies_emitted'] += 1
                cache['samples'][0]['reuse_counters']['reused_bodies'] += 1
                if scenario != 'cold':
                    cache['setup'][0]['reuse_counters']['eligible_bodies_emitted'] += 2
                with self.assertRaisesRegex(ValueError, 'differ from exact preflight'):
                    bench._emitted_c_summary(report)
                if scenario != 'cold':
                    seed = preflight['emitted_c_checks']['medium']['setup'][0]
                    seed['reuse_counters']['eligible_bodies_emitted'] += 1
                    self.assertFalse(bench._emitted_c_preflight_valid(preflight, Path(temp), pins, scenario=scenario))
                    seed['reuse_counters']['eligible_bodies_emitted'] -= 1
                    seed['duration_ns'] = 100
                    self.assertFalse(bench._emitted_c_preflight_valid(preflight, Path(temp), pins, scenario=scenario))

    def test_split_cli_restricts_scenarios_to_100k(self):
        with patch.object(bench, 'quick_emitted_c') as run:
            bench.main(['quick-emitted-c', '--output-dir', '/tmp/unused',
                        '--workload-profile', 'hosted-100k', '--scenario', 'leaf-body'])
            run.assert_called_once_with(Path('/tmp/unused'), workload_profile='hosted-100k', scenario='leaf-body')
        with self.assertRaisesRegex(ValueError, 'require the hosted-100k'):
            bench.quick_emitted_c('/tmp/unused', workload_profile='hosted-10k', scenario='cold')

    def test_artifact_cli_is_separate_and_retains_split_profile_restrictions(self):
        with patch.object(bench, 'quick_emitted_c_artifact') as run:
            bench.main(['quick-emitted-c-artifact', '--output-dir', '/tmp/unused',
                        '--workload-profile', 'hosted-100k', '--scenario', 'cold'])
            run.assert_called_once_with(Path('/tmp/unused'), workload_profile='hosted-100k',
                                        scenario='cold')
        with self.assertRaisesRegex(ValueError, 'require the hosted-100k'):
            bench.quick_emitted_c_artifact('/tmp/unused', workload_profile='hosted-10k',
                                           scenario='cold')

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
