"""Fail-closed contracts for unit/corpus shard receipt aggregation."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import ci_aggregate


class ShardReceiptAggregateTests(unittest.TestCase):
    def receipt(self, phase, index, count, *, commit='commit', run_id='run', attempt='1'):
        value = {
            'format': 'unified.ci-receipt.v1', 'commit': commit,
            'source_hash': hashlib.sha256(b'source.py\0digest\n').hexdigest(),
            'arch': 'x64', 'machine': 'x86_64', 'run_id': run_id, 'attempt': attempt,
            'phase': phase, 'command': ['python', phase], 'timeout_seconds': 60,
            'status': 'passed', 'completed': True, 'returncode': 0,
            'post_hashes_verified': True, 'sources': {'source.py': 'digest'},
            'shard_index': index, 'shard_count': count,
        }
        return value

    def write_unit_shards(self, root, *, count=5, indexes=None, **context):
        indexes = range(count) if indexes is None else indexes
        directory = root / 'units'
        directory.mkdir(parents=True, exist_ok=True)
        for index in indexes:
            path = directory / f'units-shard-{index}.json'
            path.write_text(json.dumps(self.receipt('units', index, count, **context)))

    def test_receipt_loader_requires_every_distinct_shard(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.write_unit_shards(root)
            receipts = ci_aggregate.load_receipts(root, 'units', 5)
            self.assertEqual([item['shard_index'] for item in receipts], list(range(5)))
            (root / 'units' / 'units-shard-4.json').unlink()
            with self.assertRaisesRegex(ValueError, 'expected 5 receipts'):
                ci_aggregate.load_receipts(root, 'units', 5)

    def test_receipt_loader_rejects_duplicate_or_wrong_shard_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.write_unit_shards(root, indexes=range(4))
            (root / 'units' / 'units-shard-4.json').write_text(
                json.dumps(self.receipt('units', 3, 5)))
            with self.assertRaisesRegex(ValueError, 'missing, duplicated, or mismatched'):
                ci_aggregate.load_receipts(root, 'units', 5)

    def test_receipt_loader_requires_all_four_corpus_shards(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / 'corpus'
            directory.mkdir()
            for index in range(4):
                (directory / f'corpus-shard-{index}.json').write_text(
                    json.dumps(self.receipt('corpus', index, 4)))
            receipts = ci_aggregate.load_receipts(root, 'corpus', 4)
            self.assertEqual([item['shard_index'] for item in receipts], list(range(4)))
            (directory / 'corpus-shard-3.json').unlink()
            with self.assertRaisesRegex(ValueError, 'expected 4 receipts'):
                ci_aggregate.load_receipts(root, 'corpus', 4)

    def test_aggregate_requires_exact_commit_run_and_attempt_across_all_shards(self):
        source_hash = hashlib.sha256(b'source.py\0digest\n').hexdigest()
        source_patch = patch.object(ci_aggregate, 'checkout_sources',
                                    return_value={'source.py': 'digest'})
        load_patch = patch.object(ci_aggregate, 'load_receipts')
        inventory_patch = patch.object(ci_aggregate, 'check_inventory')
        union_patch = patch.object(ci_aggregate, 'validate_shard_unions')
        with source_patch, load_patch as load, inventory_patch, union_patch:
            groups = {
                'units': [self.receipt('units', index, 5) for index in range(5)],
                'corpus': [self.receipt('corpus', index, 4) for index in range(4)],
                'wasmtime': [self.receipt('wasmtime', None, None)],
            }
            for phase, values in groups.items():
                for item in values:
                    item['source_hash'] = source_hash
                    if phase == 'units':
                        item['unit_inventory'] = {
                            'shard_index': item['shard_index'],
                            'shard_count': item['shard_count']}
                    if phase in {'units', 'corpus'}:
                        item.update(producer_format='unified.conformance.v2',
                                    producer_phase=phase, producer_complete=True)
            load.side_effect = lambda _root, phase, _expected: groups[phase]
            passed = ci_aggregate.validate(
                Path('.'), arch='x64', machine='x86_64', commit='commit',
                run_id='run', attempt='1', unit_shards=5, corpus_shards=4)
            self.assertEqual(passed['status'], 'passed')

            loaded = []
            load.side_effect = lambda _root, phase, _expected: loaded.append(phase) or groups[phase]
            partial = ci_aggregate.validate(
                Path('.'), arch='x64', machine='x86_64', commit='commit', run_id='run',
                attempt='1', unit_shards=5, corpus_shards=4, reused=('units', 'wasmtime'))
            self.assertEqual((partial['phases'], partial['reused'], loaded),
                             (['corpus'], ['units', 'wasmtime'], ['corpus']))
            with self.assertRaisesRegex(ValueError, 'nothing to aggregate'):
                ci_aggregate.validate(
                    Path('.'), arch='x64', machine='x86_64', commit='commit', run_id='run',
                    attempt='1', unit_shards=5, corpus_shards=4, reused=ci_aggregate.PHASES)
            load.side_effect = lambda _root, phase, _expected: groups[phase]

            for key, wrong in (('commit', 'other-commit'), ('run_id', 'other-run'),
                               ('attempt', '2')):
                groups['corpus'][2][key] = wrong
                with self.subTest(field=key):
                    with self.assertRaisesRegex(ValueError, f'{key} mismatch|one source/run context'):
                        ci_aggregate.validate(
                            Path('.'), arch='x64', machine='x86_64', commit='commit',
                            run_id='run', attempt='1', unit_shards=5, corpus_shards=4)
                groups['corpus'][2][key] = {'commit': 'commit', 'run_id': 'run',
                                            'attempt': '1'}[key]


if __name__ == '__main__':
    unittest.main()
