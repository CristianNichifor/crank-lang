"""Focused phase-driver receipt promotion and missing-evidence contracts."""
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from scripts import ci_verify


def unit_detail():
    return {
        'format': 'unified.conformance.v2', 'phase': 'units', 'complete': True,
        'results': [{'passed': True}],
        'planned_tasks': ['units:unittest-discovery'],
        'attempted_tasks': ['units:unittest-discovery'],
        'completed_tasks': ['units:unittest-discovery'],
        'unit_inventory': {
            'format': 'unified.units.v1', 'complete': True, 'passed': True,
            'expected': ['fixture.Test.test_ok'],
            'expected_occurrences': [{'raw_id': 'fixture.Test.test_ok', 'occurrence_id': 0}],
            'outcomes': [{'id': 'fixture.Test.test_ok', 'raw_id': 'fixture.Test.test_ok',
                          'occurrence_id': 0, 'outcome': 'ok', 'subtests': []}],
            'loader_errors': [],
            'runner_error': None,
            'fixture_events': [],
        },
        'direct_wasm': {},
    }


class PhaseDriverTests(unittest.TestCase):
    def test_promote_detail_requires_complete_matching_receipt(self):
        report = {}
        ci_verify.promote_detail('units', unit_detail(), report)
        self.assertEqual(report['producer_phase'], 'units')
        self.assertTrue(report['producer_complete'])
        self.assertEqual(report['unit_inventory']['outcomes'][0]['outcome'], 'ok')

        for mutation in (
            lambda value: value.update(complete=False),
            lambda value: value.update(phase='corpus'),
            lambda value: value['results'][0].update(passed=False),
        ):
            detail = unit_detail()
            mutation(detail)
            with self.subTest(detail=detail):
                with self.assertRaises(ValueError):
                    ci_verify.promote_detail('units', detail, {})

    def test_phase_fails_when_detail_is_missing_or_malformed(self):
        for malformed in (False, True):
            with self.subTest(malformed=malformed), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                detail = root / 'outputs' / 'conformance' / 'report.json'
                if malformed:
                    detail.parent.mkdir(parents=True)
                    detail.write_text('{not-json')
                output = root / 'outputs' / 'ci'
                output.mkdir(parents=True)
                stream_result = SimpleNamespace(returncode=0, child_returncode=0,
                                                timed_out=False, errors=())
                with patch.object(ci_verify, 'ROOT', root), \
                     patch.object(ci_verify, 'OUTPUT', output), \
                     patch.object(ci_verify, 'COMMANDS', {'units': (['true'], 60)}), \
                     patch.object(ci_verify, 'sources', return_value={'tracked': 'digest'}), \
                     patch.object(ci_verify, 'stream_process', return_value=stream_result):
                    self.assertEqual(ci_verify.phase('units'), 1)
                receipt = json.loads((output / 'units.json').read_text())
                self.assertEqual(receipt['status'], 'failed')
                self.assertFalse(receipt['completed'])
                self.assertIn('inventory_error', receipt)

    def test_several_shards_run_at_once_with_their_own_evidence(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / 'outputs' / 'ci'
            output.mkdir(parents=True)
            commands = []
            def stream(command, **options):
                commands.append((command, options['stdout_log'].name))
                return SimpleNamespace(returncode=1, child_returncode=1, timed_out=False, errors=())
            with patch.object(ci_verify, 'ROOT', root), \
                 patch.object(ci_verify, 'OUTPUT', output), \
                 patch.object(ci_verify, 'COMMANDS',
                              {'units': (['crank', '--output-dir', 'outputs/conformance'], 60)}), \
                 patch.object(ci_verify, 'sources', return_value={'tracked': 'digest'}), \
                 patch.object(ci_verify, 'stream_process', side_effect=stream):
                self.assertEqual(ci_verify.phases('units', [0, 2], 3), 1)
                with self.assertRaises(ValueError):
                    ci_verify.phases('units', [1, 1], 3)
            evidence = Path('outputs', 'conformance')
            self.assertEqual(sorted(commands), [
                (['crank', '--output-dir', str(evidence / 'units-shard-0-of-3'),
                  '--shard-index', '0', '--shard-count', '3'], 'units-shard-0.stdout.log'),
                (['crank', '--output-dir', str(evidence / 'units-shard-2-of-3'),
                  '--shard-index', '2', '--shard-count', '3'], 'units-shard-2.stdout.log')])
            for index in (0, 2):
                receipt = json.loads((output / f'units-shard-{index}.json').read_text())
                self.assertEqual((receipt['shard_index'], receipt['shard_count']), (index, 3))

    def test_runner_architecture_is_normalized(self):
        with patch.dict(ci_verify.os.environ, {'RUNNER_ARCH': 'X64'}, clear=False), \
             patch.object(ci_verify, 'sources', return_value={'tracked': 'digest'}), \
             patch.object(ci_verify, 'capture', return_value='abc123'):
            context = ci_verify.run_context('units')
        self.assertEqual(context['arch'], 'x64')


if __name__ == '__main__':
    unittest.main()
