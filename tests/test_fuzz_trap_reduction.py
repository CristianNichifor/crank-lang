"""Campaign reduction with synthetic backend results and no toolchain."""
import base64
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.checks import fuzz_differential as fuzz


class TrapReductionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.program = Path(folder.name) / 'demo.crk'
        self.program.touch()
        self.seed = self.program.with_suffix('.bin')
        self.seed.write_bytes(b'abcXdef')
        self.case = self.program.with_suffix('.json')
        checked = patch('tools.checks.conformance.checked')
        self.addCleanup(checked.stop)
        checked.start().return_value.functions = {'main': None}
        uses = patch('crank_lang.semantics.host_uses.HostUses')
        self.addCleanup(uses.stop)
        uses.start().return_value.reachable.return_value = []

    @staticmethod
    def results(status='trap', site='demo.crk:2:5: error[R004]', backend='native'):
        results = {name: {'status': 'exit:0', 'output': b''}
                   for name in ('interpreter', 'native', 'clang-wasm', 'direct-wasm')}
        results[backend]['status'] = status
        if status == 'trap' and site:
            results[backend]['trap_site'] = site
        return results

    def campaign(self, execute, **kwargs):
        with patch.object(fuzz, 'execute_checked', side_effect=execute) as run:
            report = fuzz.replay(self.program, self.seed, False, mutations=1, **kwargs)
        self.assertEqual(report['outcome'], 'diverged')
        self.assertEqual(base64.b64decode(report['input_base64']), b'abcXdef')
        self.assertEqual(self.seed.read_bytes(), b'abcXdef')
        return report, run.call_count

    def test_only_same_site_code_backend_status_and_stdout_groups_survive(self):
        changed_output = self.results()
        changed_output['native']['output'] = b'different'
        for mismatch in (self.results(site='demo.crk:4:5: error[R004]'),
                         self.results(site='demo.crk:2:5: error[R005]'),
                         self.results(backend='direct-wasm'), self.results('exit:1'), changed_output):
            with self.subTest(mismatch=mismatch):
                def execute(typed, folder, release, data, **options):
                    self.assertTrue(options['capture_sites'])
                    return self.results() if b'X' in data else mismatch

                report, count = self.campaign(execute)
                self.assertEqual(base64.b64decode(report['minimized_input_base64']), b'X')
                self.assertLessEqual(report['reduction_trials'], 32)
                self.assertEqual(count, report['reduction_trials'] + 3)

    def test_nonzero_exit_and_unstable_trap(self):
        report, count = self.campaign(lambda *a, **kw: self.results('exit:2'))
        self.assertEqual(report['minimized_input_bytes'], 0)
        self.assertEqual(count, 4)
        stable = self.results()
        changed = self.results(site='demo.crk:3:5: error[R004]')
        for sequence in ([stable, changed], [stable, stable, stable, changed]):
            report, count = self.campaign(sequence)
            self.assertIn('reduction_error', report)
            self.assertNotIn('minimized_input_base64', report)
            self.assertEqual(count, len(sequence))

    def test_skip_missing_sites_signals_and_opt_out(self):
        for result, options in ((self.results(site=None), {}), (self.results('exit:-9'), {}),
                                (self.results('exit:999'), {}), (self.results(), {'reduce_failure': False})):
            report, count = self.campaign([result], **options)
            self.assertNotIn('trial_limit', report)
            self.assertEqual(count, 1)

    def test_saved_trap_site_and_legacy_reports(self):
        report, _ = self.campaign(lambda *a, **kw: self.results())
        self.case.write_text(json.dumps(report))
        changed = self.results(site='demo.crk:3:5: error[R004]')
        with patch.object(fuzz, 'execute_checked', return_value=changed):
            for reduced in (False, True):
                replay = fuzz.replay(self.program, None, False, case_path=self.case, reduced=reduced)
                self.assertFalse(replay['reproduced'])
            del report['results']['native']['trap_site']
            self.case.write_text(json.dumps(report))
            replay = fuzz.replay(self.program, None, False, case_path=self.case)
            self.assertTrue(replay['exact_match'])

    def test_checked_location_or_wasm_instruction(self):
        result = {}
        fuzz.record_trap_site(result, 'error[R004]: unknown')
        self.assertEqual(result, {})
        fuzz.record_trap_site(result, 'unreachable', ['wasm-function[3]:0x42'])
        self.assertEqual(result['trap_site'], 'wasm-function[3]:0x42: unreachable')
        fuzz.record_trap_site(result, 'C:/demo.crk:1:3: error[R004]: index 3')
        self.assertEqual(result['trap_site'], 'C:/demo.crk:1:3: error[R004]')
