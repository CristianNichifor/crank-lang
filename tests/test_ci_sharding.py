"""Deterministic partition contracts for the sharded correctness phases."""
from functools import lru_cache
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.checks import conformance


ROOT = Path(__file__).resolve().parents[1]


# Compiling every fixture takes half a minute; the plans use nothing of it but the names of the tests.
compiled_once = patch.object(conformance, '_corpus_program', lru_cache(maxsize=None)(
    lambda path, compile=conformance._corpus_program: SimpleNamespace(tests=compile(path).tests)))


@lru_cache(maxsize=None)
@compiled_once
def full_plan():
    return conformance.corpus_inventory(ROOT)


@lru_cache(maxsize=None)
@compiled_once
def shard_plans():
    return tuple(conformance.corpus_shard_inventory(ROOT, index, 4) for index in range(4))


class CorpusShardInventoryTests(unittest.TestCase):
    def test_test_only_program_is_invalid_for_both_corpus_plans(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            fixture = root / "tests/pass/missing.crk"
            fixture.parent.mkdir(parents=True)
            fixture.write_text('test "embedded" { assert(true) }\n')
            self.assertEqual(len(conformance.checked(fixture).tests), 1)
            for plan, args in ((conformance.corpus_inventory, (root,)),
                               (conformance.corpus_shard_inventory, (root, 0, 1))):
                with self.subTest(plan=plan.__name__):
                    with self.assertRaisesRegex(ValueError, r"missing\.crk: corpus fixture requires fn main"):
                        plan(*args)

    def test_several_processes_plan_the_same_corpus(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name in ("examples/cli/main.crk", *(f"tests/{kind}/{number}.crk" for kind in ("pass", "trap") for number in range(9))):
                program = root / name
                program.parent.mkdir(parents=True, exist_ok=True)
                program.write_text(f'fn main() {{ }}\ntest "{name}" {{ assert(true) }}\n')
            plan = conformance.corpus_inventory(root)
            self.assertIn(f"corpus:positive:{Path('tests/pass/8.crk')}:embedded:0:tests/pass/8.crk:debug", plan["operations"])
            self.assertEqual(conformance.corpus_inventory(root, jobs=2), plan)
            (root / "tests/trap/8.crk").write_text('test "only" { assert(true) }\n')
            with self.assertRaisesRegex(ValueError, r"8\.crk: corpus fixture requires fn main"):
                conformance.corpus_inventory(root, jobs=2)

    def test_four_shards_cover_each_fixture_and_operation_once(self):
        full, shards = full_plan(), shard_plans()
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
        shards = shard_plans()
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
        full = full_plan()
        self.assertEqual(set(operation_owner), set(full['operations']))

    def test_shard_plan_is_repeatable_and_rejects_invalid_indices(self):
        shards = shard_plans()
        # The first shard compiles its programs again; the others only plan again.
        self.assertEqual(shards[0], conformance.corpus_shard_inventory(ROOT, 0, 4))
        with compiled_once:
            self.assertEqual(list(shards[1:]), [conformance.corpus_shard_inventory(ROOT, index, 4) for index in range(1, 4)])
        for index, count in ((-1, 4), (4, 4), (0, 0), (0, 3.5)):
            with self.subTest(index=index, count=count):
                with self.assertRaises(ValueError):
                    conformance.corpus_shard_inventory(ROOT, index, count)


if __name__ == '__main__':
    unittest.main()
