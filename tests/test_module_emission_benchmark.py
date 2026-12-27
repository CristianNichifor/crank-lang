"""Exercise the module emitted-C quick modes through real strict workers."""
from contextlib import redirect_stderr
from copy import deepcopy
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from tools.bench import benchmark_semantic_session as bench


class ModuleEmissionBenchmarkTests(unittest.TestCase):
    def test_module_cli_is_opt_in_for_emitted_c_modes(self):
        dest = Path('/tmp/module-emission-unused')
        for phase, function in (('quick-emitted-c', 'quick_emitted_c'),
                                ('quick-emitted-c-artifact', 'quick_emitted_c_artifact')):
            with self.subTest(phase=phase), patch.object(bench, function) as run:
                bench.main([phase, '--output-dir', str(dest), '--module'])
                run.assert_called_once_with(dest, workload_profile='standard-50k',
                                            scenario='all', module=True)
        with redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit):
            bench.main(['quick-function-reuse', '--output-dir', str(dest), '--module'])
        self.assertIn('--module requires a semantic or emitted-C quick phase', stderr.getvalue())

    def test_both_module_modes_verify_and_measure_real_workers(self):
        # Exercise the split protocol and one paired round with the same small
        # workload in both modes. Keep the actual strict worker launcher.
        profile = {'hosted-100k': {'name': 'small', 'requested_lines': 120}}
        with (tempfile.TemporaryDirectory() as directory,
              patch.dict(bench.EMITTED_C_WORKLOAD_PROFILES, profile),
              patch.object(bench, '_require_clean_checkout'),
              patch.object(bench, 'pins', return_value={'commit': 'test'})):
            dest = Path(directory)
            cases = ((bench.quick_emitted_c, bench.MODULE_EMITTED_C_KIND, 'all'),
                     (bench.quick_emitted_c_artifact, bench.MODULE_EMITTED_C_ARTIFACT_KIND, 'leaf-body'))
            for run, kind, scenario in cases:
                with self.subTest(kind=kind):
                    report = run(dest, module=True, workload_profile='hosted-100k', scenario=scenario)
                    self.assertEqual(report['phase'], f'quick-{kind}')
                    self.assertTrue((dest / f'{kind}-raw.json').is_file())
                    markdown = (dest / f'{kind}-report.md').read_text()
                    verification = report['verification']
                    self.assertTrue(bench._module_emitted_c_preflight_valid(
                        verification, dest, bench.pins(), scenario=scenario))
                    fresh = verification['workloads']['medium']
                    candidate = verification['emitted_c_checks']['medium']
                    candidate_arm = bench.EMITTED_C_WORKER_ARMS[kind][0]
                    timed = report['rounds'][0]['workloads']['medium'][candidate_arm]
                    self.assertEqual(candidate['arm'], candidate_arm)
                    self.assertEqual(fresh['arm'], 'fresh-stable')
                    self.assertEqual(timed.get('setup'), candidate.get('setup'))
                    for actual, expected, measured in zip(candidate['samples'], fresh['samples'], timed['samples']):
                        self.assertEqual(actual['emitted_bundle_sha256'], expected['emitted_bundle_sha256'])
                        self.assertEqual(len(expected['ir_sha256']), 64)
                        self.assertGreater(measured['duration_ns'], 0)
                        self.assertNotIn('ir_oracle', measured)
                        self.assertNotIn('ir_sha256', measured)
                        self.assertNotIn('emitted_bundle_sha256', measured)
                        self.assertEqual(actual['module_counters'], measured['module_counters'])
                    if scenario == 'all':
                        self.assertIn('ModuleEditSession.compile()', markdown)
                        for actual in candidate['samples']:
                            self.assertEqual(actual['ir_oracle'], bench.MODULE_IR_ORACLE)
                            self.assertEqual(len(actual['ir_sha256']), 64)
                        invalid = deepcopy(verification)
                        invalid['emitted_c_checks']['medium']['samples'][0].pop('ir_oracle')
                    else:
                        self.assertIn('ModuleEditSession.emit()', markdown)
                        self.assertEqual(candidate['candidate_coverage'], 'complete-emitted-bundle')
                        self.assertEqual(candidate['setup'][0]['scenario'], 'cold')
                        self.assertIsNone(candidate['setup'][0]['duration_ns'])
                        sample = candidate['samples'][0]
                        self.assertNotIn('ir_sha256', sample)
                        self.assertNotIn('emission_counters', sample)
                        invalid = deepcopy(verification)
                        invalid['emitted_c_checks']['medium']['samples'][0]['emitted_bundle_sha256'] = '0' * 64
                    self.assertFalse(bench._module_emitted_c_preflight_valid(
                        invalid, dest, bench.pins(), scenario=scenario))
                    leaf_counts = candidate['samples'][-1]['module_counters']
                    self.assertEqual(leaf_counts, {'checked': 1, 'reused': 3, 'fallback': None})

    def test_timing_excludes_verification_and_module_fallback_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'client.py'
            script.write_text(textwrap.dedent('''
                from pathlib import Path
                from unittest.mock import patch
                from tools.bench import benchmark_semantic_session as bench
                from tools.bench.module_edit import ModuleEditSession
                from crank_lang.incremental import program_join

                config = dict(mode='verify', benchmark_kind=bench.MODULE_EMITTED_C_KIND,
                    arm='module-compile', work_dir=str(Path(__file__).parent / 'work'),
                    workload=dict(name='small', requested_lines=120, modules=2), scenarios=['unchanged'])
                reference = bench.run_worker(dict(config, arm='fresh-stable'))
                verified_hashes = []
                verify_ir = ModuleEditSession.verify_ir

                def record_verified_ir(session, ir):
                    verify_ir(session, ir)
                    verified_hashes.append(bench.canonical_ir_sha256(ir))

                with patch.object(ModuleEditSession, 'verify_ir', record_verified_ir):
                    verified = bench.run_worker(dict(config, reference=reference))
                assert verified_hashes == [verified['samples'][0]['ir_sha256']]
                config.update(reference=reference)
                with patch.object(program_join, 'lowered_program', return_value=None):
                    try:
                        bench.run_worker(config)
                    except ValueError as error:
                        assert 'fell back: unsupported program join' in str(error), error
                    else:
                        raise AssertionError('Fallback was accepted as a module result')
                config.update(mode='measure', fingerprint_ir=False,
                              verification_scope='preflight-only', reference_setup=verified['setup'])
                with (patch.object(bench.time, 'perf_counter_ns', side_effect=[100, 200]) as clock,
                      patch.object(bench, 'canonical_ir_sha256', side_effect=AssertionError('timed IR hash')),
                      patch.object(bench, '_emitted_bundle_sha256', side_effect=AssertionError('timed bundle hash')),
                      patch.object(ModuleEditSession, 'verify_ir', side_effect=AssertionError('timed IR check'))):
                    timed = bench.run_worker(config)
                assert clock.call_count == 2
                assert timed['samples'][0]['duration_ns'] == 100
                assert timed['setup'] == verified['setup']

                artifact = dict(mode='verify', benchmark_kind=bench.MODULE_EMITTED_C_ARTIFACT_KIND,
                    work_dir=config['work_dir'], workload=config['workload'], scenarios=['cold'])
                reference = bench.run_worker(dict(artifact, arm='fresh-stable'))
                with (patch.object(ModuleEditSession, 'compile', side_effect=AssertionError('artifact compile')),
                      patch.object(ModuleEditSession, 'verify_ir', side_effect=AssertionError('artifact IR check'))):
                    bench.run_worker(dict(artifact, arm='module-emit', reference=reference))
                import sys
                assert 'crank_lang.backends.c.emitted_c' not in sys.modules
                assert 'crank_lang.incremental.incremental_functions' not in sys.modules
                assert 'crank_lang.incremental.semantic_session' not in sys.modules
            '''))
            bootstrap = bench.ROOT / 'crank_lang/incremental/compiler_bootstrap.py'
            result = subprocess.run([sys.executable, '-I', '-S', str(bootstrap), str(script)],
                                    cwd=bench.ROOT, capture_output=True, text=True, timeout=90)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
