"""Fail-closed tests for split CI receipt aggregation."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import ci_aggregate
from tools.checks import conformance


def receipt(phase, *, source_hash='source-hash', **overrides):
    value = {
        'format': 'unified.ci-receipt.v1',
        'commit': 'abc123',
        'source_hash': source_hash,
        'arch': 'x64',
        'machine': 'x86_64',
        'run_id': '42',
        'attempt': '1',
        'phase': phase,
        'command': ['python', 'phase.py'],
        'timeout_seconds': 60,
        'status': 'passed',
        'completed': True,
        'returncode': 0,
        'sources': {'tracked.py': 'digest'},
        'post_hashes_verified': True,
        'inventory': {
            'expected': ['task-1'],
            'attempted': ['task-1'],
            'completed': ['task-1'],
        },
    }
    value.update(overrides)
    return value


class AggregateReceiptTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        valid_source_hash = hashlib.sha256(b'tracked.py\x00digest\n').hexdigest()
        self.source_patch = patch.object(
            ci_aggregate, 'checkout_sources', return_value={'tracked.py': 'digest'})
        self.source_patch.start()
        self.addCleanup(self.source_patch.stop)
        self.corpus_patch = patch.object(
            conformance, 'corpus_inventory', return_value={
                'tasks': ['task-1'], 'operations': [{'key': 'operation-1'}]})
        self.corpus_patch.start()
        self.addCleanup(self.corpus_patch.stop)
        unit_id = 'tests.test_example.Example.test_one'
        self.unit_patch = patch.object(ci_aggregate, 'unit_expected_inventory',
                                       return_value=[unit_id])
        self.unit_patch.start()
        self.addCleanup(self.unit_patch.stop)
        schedule_patch = None
        for phase in ci_aggregate.PHASES:
            (self.root / phase).mkdir()
            fields = {}
            if phase == 'units':
                fields['unit_inventory'] = {
                    'format': 'unified.units.v1', 'complete': True, 'passed': True,
                    'expected': [unit_id],
                    'expected_occurrences': [{'raw_id': unit_id, 'occurrence_id': 0}],
                    'outcomes': [{'id': unit_id,
                                  'raw_id': unit_id,
                                  'occurrence_id': 0, 'outcome': 'ok', 'subtests': []}],
                    'loader_errors': [], 'runner_error': None, 'fixture_events': [],
                }
                fields.update(producer_format='unified.conformance.v2',
                              producer_phase='units', producer_complete=True)
            if phase == 'corpus':
                fields.update(producer_format='unified.conformance.v2',
                              producer_phase='corpus', producer_complete=True,
                              planned_tasks=['task-1'], attempted_tasks=['task-1'],
                              completed_tasks=['task-1'],
                              planned_operations=[{'key': 'operation-1'}],
                              attempted_operations=[{'key': 'operation-1'}],
                              completed_operations=[{'key': 'operation-1'}],
                              direct_wasm={'supported': sorted(conformance.DIRECT_REQUIRED)})
            if phase == 'wasmtime':
                groups = {
                    'growable': 16, 'bounded': 2, 'bounded-oom': 2,
                    'foundation': 8, 'fixed-region': 2, 'readonly': 8, 'trap': 2,
                }
                tasks = [
                    {'group': group, 'backend': f'backend-{index % 2}',
                     'source': f'{group}-{index}',
                     'calls': [{'export': 'main', 'args': [], 'input_bytes': 0,
                                'input_sha256': 'input', 'round': 0}]}
                    for group, count in groups.items()
                    for index in range(count)
                ]
                tasks[0]['calls'] = [
                    {'export': 'main', 'args': [], 'input_bytes': index,
                     'input_sha256': f'input-{index}', 'round': index}
                    for index in range(183)
                ]
                fields['inventory'] = {
                    'expected': tasks, 'attempted': tasks,
                    'completed': tasks,
                    'expected_groups': ['bounded', 'bounded-oom', 'fixed-region',
                                        'foundation', 'growable', 'readonly', 'trap'],
                    'expected_calls': 222, 'completed_calls': 222,
                }
                schedule_patch = patch.object(
                    ci_aggregate, 'expected_wasmtime_schedule',
                    return_value={(task['group'], task['backend'], task['source']): task['calls']
                                  for task in tasks})
            (self.root / phase / f'{phase}.json').write_text(
                json.dumps(receipt(phase, source_hash=valid_source_hash, **fields)) + '\n')
        if schedule_patch is not None:
            schedule_patch.start()
            self.addCleanup(schedule_patch.stop)

    def validate(self):
        return ci_aggregate.validate(
            self.root, arch='x64', machine='x86_64', commit='abc123',
            run_id='42', attempt='1')

    def test_complete_current_receipts_pass(self):
        self.assertEqual(self.validate()['status'], 'passed')

    def test_omitting_operation_from_all_receipt_lists_still_fails(self):
        path = self.root / 'corpus' / 'corpus.json'
        value = json.loads(path.read_text())
        for field in ('planned_operations', 'attempted_operations', 'completed_operations'):
            value[field] = ['substituted-operation']
        path.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, 'independent plan'):
            self.validate()

    def test_missing_returncode_is_not_treated_as_success(self):
        path = self.root / 'units' / 'units.json'
        value = json.loads(path.read_text())
        del value['returncode']
        path.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, 'return code'):
            self.validate()

    def test_source_hash_must_match_source_inventory(self):
        path = self.root / 'units' / 'units.json'
        value = json.loads(path.read_text())
        value['source_hash'] = hashlib.sha256(b'not-the-inventory').hexdigest()
        path.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, 'source hash'):
            self.validate()

    def test_phase_receipt_must_declare_complete_task_inventory(self):
        path = self.root / 'corpus' / 'corpus.json'
        value = json.loads(path.read_text())
        value['inventory']['expected'] = None
        path.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, 'planned_tasks'):
            self.validate()

    def test_duplicate_task_occurrences_are_rejected(self):
        path = self.root / 'wasmtime' / 'wasmtime.json'
        value = json.loads(path.read_text())
        value['inventory']['completed'] = ['task-1', 'task-1']
        path.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            self.validate()

    def test_wrong_attempt_is_not_reused_as_current_success(self):
        path = self.root / 'units' / 'units.json'
        value = json.loads(path.read_text())
        value['attempt'] = 'previous'
        path.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, 'attempt mismatch'):
            self.validate()

    def test_checked_out_source_mutation_rejects_stale_receipts(self):
        self.source_patch.stop()
        self.source_patch = patch.object(
            ci_aggregate, 'checkout_sources', return_value={'tracked.py': 'changed'})
        self.source_patch.start()
        with self.assertRaisesRegex(ValueError, 'differs from checked-out source'):
            self.validate()

    def test_units_must_account_for_each_discovered_test_outcome(self):
        path = self.root / 'units' / 'units.json'
        value = json.loads(path.read_text())
        value['unit_inventory']['outcomes'] = []
        path.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, 'unit.*(outcome|inventory|discovery)'):
            self.validate()

    def test_unit_loader_error_is_never_a_complete_success(self):
        path = self.root / 'units' / 'units.json'
        value = json.loads(path.read_text())
        value['unit_inventory']['loader_errors'] = ['test_broken import failed']
        path.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, 'discovery|runner'):
            self.validate()

    def test_unit_duplicate_discovery_identity_is_rejected(self):
        path = self.root / 'units' / 'units.json'
        value = json.loads(path.read_text())
        duplicate = value['unit_inventory']['expected'][0]
        value['unit_inventory']['expected'].append(duplicate)
        path.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, 'duplicate|unit'):
            self.validate()

    def test_wasmtime_cannot_replace_or_omit_a_scheduled_variant(self):
        path = self.root / 'wasmtime' / 'wasmtime.json'
        value = json.loads(path.read_text())
        for key in ('expected', 'attempted', 'completed'):
            value['inventory'][key].pop()
        path.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, 'variant|schedule|40'):
            self.validate()

    def test_wasmtime_same_count_substitution_is_rejected(self):
        path = self.root / 'wasmtime' / 'wasmtime.json'
        value = json.loads(path.read_text())
        replacement = {'group': 'not-scheduled', 'backend': 'backend-0',
                       'source': 'not-scheduled',
                       'calls': [{'export': 'main', 'args': [], 'input_bytes': 0,
                                  'input_sha256': 'replacement', 'round': 0}]}
        for key in ('expected', 'attempted', 'completed'):
            value['inventory'][key][-1] = replacement
        path.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, 'variant|schedule|group'):
            self.validate()

    def test_real_wasmtime_planner_has_all_variants_and_calls(self):
        worktree = Path(__file__).parents[1]
        planner = worktree / 'outputs' / 'portability-tools' / 'bin' / 'python'
        if not planner.exists():
            planner = worktree.parents[2] / 'outputs' / 'portability-tools' / 'bin' / 'python'
        if not planner.exists():
            self.skipTest('pinned portability interpreter is unavailable')
        probe = subprocess.run(
            [str(planner), '-c',
             'from scripts.ci_aggregate import expected_wasmtime_schedule as f; '
             'x=f(); print(len(x)); print(sum(len(v) for v in x.values()))'],
            cwd=worktree, capture_output=True, text=True, check=True)
        self.assertEqual(probe.stdout.splitlines(), ['44', '262'])


if __name__ == '__main__':
    unittest.main()
