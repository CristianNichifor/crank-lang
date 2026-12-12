"""Deterministic partition contracts for the sharded correctness phases."""
from pathlib import Path
import unittest

from tools.checks import conformance


ROOT = Path(__file__).resolve().parents[1]


class CorpusShardInventoryTests(unittest.TestCase):
    def test_four_shards_cover_each_fixture_and_operation_once(self):
        full = conformance.corpus_inventory(ROOT)
        shards = [conformance.corpus_shard_inventory(ROOT, index, 4)
                  for index in range(4)]
        for field in ('tasks', 'operations'):
            all_items = full[field]
            shard_items = [item for shard in shards for item in shard[field]]
            self.assertEqual(len(shard_items), len(set(shard_items)), field)
            self.assertEqual(set(shard_items), set(all_items), field)
        for special in ('corpus:native-c-import-sanitizers',
                        'corpus:direct-required-coverage'):
            self.assertIn(special, shards[0]['tasks'])
            self.assertTrue(all(special not in shard['tasks'] for shard in shards[1:]))

    def test_fixture_operations_remain_with_their_fixture_task(self):
        shards = [conformance.corpus_shard_inventory(ROOT, index, 4)
                  for index in range(4)]
        task_owner = {}
        for index, shard in enumerate(shards):
            for task in shard['tasks']:
                if task.startswith(('corpus:reject:', 'corpus:positive:', 'corpus:trap:')):
                    label = task.split(':', 2)[2]
                    self.assertNotIn(label, task_owner)
                    task_owner[label] = index
        operation_owner = {}
        for index, shard in enumerate(shards):
            for operation in shard['operations']:
                label = operation.split(':', 3)[2]
                self.assertEqual(task_owner.get(label), index)
                self.assertNotIn(operation, operation_owner)
                operation_owner[operation] = index
        full = conformance.corpus_inventory(ROOT)
        self.assertEqual(set(operation_owner), set(full['operations']))

    def test_shard_plan_is_repeatable_and_rejects_invalid_indices(self):
        expected = [conformance.corpus_shard_inventory(ROOT, index, 4)
                    for index in range(4)]
        self.assertEqual(expected, [conformance.corpus_shard_inventory(ROOT, index, 4)
                                    for index in range(4)])
        for index, count in ((-1, 4), (4, 4), (0, 0), (0, 3.5)):
            with self.subTest(index=index, count=count):
                with self.assertRaises(ValueError):
                    conformance.corpus_shard_inventory(ROOT, index, count)


if __name__ == '__main__':
    unittest.main()
