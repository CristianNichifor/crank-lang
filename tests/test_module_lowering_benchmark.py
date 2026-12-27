"""Exercise semantic-only module lowering through the strict workers."""
from copy import deepcopy
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from tools.bench import benchmark_semantic_session as bench


class ModuleLoweringBenchmarkTests(unittest.TestCase):
    def test_module_cli_opts_in_to_semantic_lowering(self):
        dest = Path('/tmp/module-lowering-unused')
        with patch.object(bench, 'quick') as run:
            bench.main(['quick', '--output-dir', str(dest), '--module'])
            run.assert_called_once_with(dest, module=True)
        with patch.object(bench, 'quick') as run:
            bench.main(['quick', '--output-dir', str(dest)])
            run.assert_called_once_with(dest)

    def test_small_paired_protocol_checks_fingerprints_sources_and_counts(self):
        pins = {'commit': 'test', 'sources': {'benchmark_semantic_session.py': 'test'}}
        with (tempfile.TemporaryDirectory() as directory,
              patch.dict(bench.SIZES, medium=120),
              patch.object(bench, 'pins', return_value=pins),
              patch.object(bench, '_require_clean_checkout')):
            dest = Path(directory)
            report = bench.quick(dest, module=True)
            self.assertEqual(report['phase'], 'quick-module-lowering')
            self.assertEqual(report['format'], bench.MODULE_LOWERING_FORMAT)
            self.assertTrue((dest / 'module-lowering-raw.json').is_file())
            self.assertTrue((dest / 'module-lowering-verification.json').is_file())
            markdown = (dest / 'module-lowering-report.md').read_text()
            self.assertIn('ModuleEditSession.lower()', markdown)
            self.assertIn('ModuleEditSession.verify_ir()', markdown)
            self.assertFalse((dest / 'raw.json').exists())

            verification = report['verification']
            self.assertTrue(bench._quick_verification_valid(verification, dest, pins, module=True))
            self.assertFalse(bench._quick_verification_valid(verification, dest, pins))
            self.assertFalse(bench._quick_verification_valid(verification, dest, {}, module=True))
            self.assertFalse(bench._quick_verification_valid(verification, dest / 'other', pins, module=True))
            fresh = verification['workloads']['medium']
            candidate = verification['module_checks']['medium']
            for actual, expected in zip(candidate['samples'], fresh['samples']):
                self.assertEqual(actual['sources'], expected['sources'])
                self.assertEqual(actual['ir_oracle'], bench.MODULE_IR_ORACLE)
                self.assertEqual(len(actual['ir_sha256']), 64)
                self.assertEqual(len(expected['ir_sha256']), 64)
                self.assertNotIn('ir_oracle', expected)
                self.assertNotIn('module_counters', expected)
                self.assertIsNone(actual['duration_ns'])

            module_counts = [{'scenario': scenario, 'checked': checked, 'reused': reused, 'fallback': None}
                             for scenario, checked, reused in (('cold', 4, 0), ('unchanged', 0, 4), ('leaf-body', 1, 3))]
            self.assertEqual(report['summaries']['module_counters'], module_counts)
            self.assertEqual([row['arm_order'] for row in report['rounds']],
                             [['module-lower', 'fresh'], ['fresh', 'module-lower'], ['module-lower', 'fresh']])
            verified = {'module-lower': candidate, 'fresh': fresh}
            for row in report['rounds']:
                for arm, worker in row['workloads']['medium'].items():
                    for timed, preflight in zip(worker['samples'], verified[arm]['samples']):
                        self.assertGreater(timed['duration_ns'], 0)
                        self.assertEqual(timed['sources'], preflight['sources'])
                        self.assertEqual(timed.get('module_counters'), preflight.get('module_counters'))
                        self.assertNotIn('ir_sha256', timed)
                        self.assertNotIn('ir_oracle', timed)
                        self.assertNotIn('emitted_bundle_sha256', timed)

            for changed in ({'ir_oracle': 'unknown'}, {'ir_sha256': 'x' * 64},
                            {'module_counters': {'checked': 0, 'reused': 4, 'fallback': 'forced'}},
                            {'compiler': 'unexpected'}, {'emitted_bundle_sha256': '0' * 64}):
                invalid = deepcopy(verification)
                invalid['module_checks']['medium']['samples'][0].update(changed)
                self.assertFalse(bench._quick_verification_valid(invalid, dest, pins, module=True), changed)

            invalid = deepcopy(report)
            invalid['rounds'][0]['workloads']['medium']['module-lower']['samples'][2]['module_counters'].update(
                checked=2, reused=2)
            with self.assertRaisesRegex(ValueError, 'counters differ from preflight'):
                bench.summarize(invalid)

    def test_no_c_emission_and_no_timed_verification(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'client.py'
            script.write_text(textwrap.dedent('''
                from pathlib import Path
                from unittest.mock import patch
                from tools.bench import benchmark_semantic_session as bench
                from tools.bench import module_edit
                from crank_lang.backends.c.backend import CBackend
                from crank_lang.incremental import program_join

                session = module_edit.ModuleEditSession
                config = dict(mode='verify', benchmark_kind=bench.MODULE_LOWERING_KIND,
                    arm='fresh', work_dir=str(Path(__file__).parent / 'work'),
                    workload=dict(name='small', requested_lines=120, modules=2))
                with (patch.object(bench, 'compile_fresh_stable', side_effect=AssertionError('stable baseline')),
                      patch.object(CBackend, 'generate', side_effect=AssertionError('C generation')),
                      patch.object(session, 'emit', side_effect=AssertionError('artifact emission')),
                      patch.object(session, 'compile', side_effect=AssertionError('compile plus emission'))):
                    reference = bench.run_worker(config)
                    candidate = dict(config, arm='module-lower', reference=reference)
                    verified_hashes = []
                    verify_ir = session.verify_ir

                    def record_verified_ir(cache, ir):
                        verify_ir(cache, ir)
                        verified_hashes.append(bench.canonical_ir_sha256(ir))

                    with patch.object(session, 'verify_ir', record_verified_ir):
                        verified = bench.run_worker(candidate)
                    assert verified_hashes == [sample['ir_sha256'] for sample in verified['samples']]
                    with patch.object(session, 'verify_ir', side_effect=RuntimeError('IR oracle mismatch')):
                        try:
                            bench.run_worker(candidate)
                        except RuntimeError as error:
                            assert str(error) == 'IR oracle mismatch', error
                        else:
                            raise AssertionError('The preflight ignored an IR mismatch')

                    timing = dict(mode='measure', fingerprint_ir=False, verification_scope='preflight-only')
                    origins = [dict(config, reference=reference), dict(candidate, reference=verified)]
                    for arm in origins:
                        with (patch.object(bench.time, 'perf_counter_ns', side_effect=range(100, 700, 100)) as clock,
                              patch.object(bench, 'canonical_ir_sha256', side_effect=AssertionError('timed hash')),
                              patch.object(bench, '_emitted_bundle_sha256', side_effect=AssertionError('timed C hash')),
                              patch.object(session, 'verify_ir', side_effect=AssertionError('timed IR oracle'))):
                            timed = bench.run_worker(dict(arm, **timing))
                        assert clock.call_count == 6
                        assert [sample['duration_ns'] for sample in timed['samples']] == [100] * 3

                    with patch.object(program_join, 'lowered_program', return_value=None):
                        for rejected in (candidate, dict(candidate, **timing, reference=verified)):
                            try:
                                bench.run_worker(rejected)
                            except ValueError as error:
                                assert 'fell back: unsupported program join' in str(error), error
                            else:
                                raise AssertionError('Fallback was accepted as a module result')
                import sys
                assert 'crank_lang.incremental.semantic_session' not in sys.modules
            '''))
            bootstrap = bench.ROOT / 'crank_lang/incremental/compiler_bootstrap.py'
            result = subprocess.run([sys.executable, '-I', '-S', str(bootstrap), str(script)],
                                    cwd=bench.ROOT, capture_output=True, text=True, timeout=90)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
