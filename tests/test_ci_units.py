"""Subprocess contracts for the structured unittest phase receipt."""
import ast
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).parents[1]


class StructuredUnitRunnerTests(unittest.TestCase):
    def run_runner(self, source, shard_index=None, shard_count=None):
        with tempfile.TemporaryDirectory() as temporary:
            tests = Path(temporary) / 'tests'
            tests.mkdir()
            (tests / 'test_fixture.py').write_text(source)
            receipt = Path(temporary) / 'unit.json'
            command = [sys.executable, str(ROOT / 'scripts' / 'ci_units.py'),
                       '--tests', str(tests), '--receipt', str(receipt)]
            if shard_index is not None or shard_count is not None:
                command.extend(['--shard-index', str(shard_index),
                                '--shard-count', str(shard_count)])
            completed = subprocess.run(
                command,
                cwd=ROOT, capture_output=True, text=True)
            return completed, json.loads(receipt.read_text())

    def test_real_runner_records_skip_expected_failure_and_subtests(self):
        completed, receipt = self.run_runner('''
import unittest

class Fixture(unittest.TestCase):
    def test_ok(self):
        self.assertTrue(True)

    def test_skip(self):
        self.skipTest("platform fixture")

    @unittest.expectedFailure
    def test_expected_failure(self):
        self.fail("expected")

    def test_subtests(self):
        for value in (1, 2):
            with self.subTest(value=value):
                self.assertGreater(value, 0)
''')
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertTrue(receipt['complete'])
        self.assertTrue(receipt['passed'])
        self.assertEqual(len(receipt['expected']), 4)
        outcomes = {item['id']: item for item in receipt['outcomes']}
        self.assertEqual(outcomes['test_fixture.Fixture.test_skip']['outcome'], 'skipped')
        self.assertEqual(outcomes['test_fixture.Fixture.test_expected_failure']['outcome'],
                         'expected_failure')
        self.assertEqual(len(outcomes['test_fixture.Fixture.test_subtests']['subtests']), 2)

    def test_duplicate_raw_ids_have_distinct_occurrences(self):
        completed, receipt = self.run_runner("""
import unittest
class Fixture(unittest.TestCase):
    def test_ok(self): pass
def load_tests(loader, tests, pattern):
    return unittest.TestSuite([Fixture('test_ok'), Fixture('test_ok')])
""")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(receipt['expected'][0], receipt['expected'][1])
        self.assertEqual([x['occurrence_id'] for x in receipt['outcomes']], [0, 1])
        from scripts.ci_units import validate_receipt
        self.assertTrue(validate_receipt(receipt))

    def test_shard_uses_global_occurrence_ids_and_exact_partition(self):
        completed, receipt = self.run_runner("""
import unittest
class Fixture(unittest.TestCase):
    def test_ok(self): pass
def load_tests(loader, tests, pattern):
    return unittest.TestSuite([Fixture('test_ok') for _ in range(15)])
""", shard_index=4, shard_count=5)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(receipt['shard_index'], 4)
        self.assertEqual(receipt['shard_count'], 5)
        self.assertEqual(receipt['expected_occurrences'], [
            {'raw_id': receipt['expected'][0], 'occurrence_id': index}
            for index in (4, 9, 14)])
        self.assertEqual([item['occurrence_id'] for item in receipt['outcomes']], [4, 9, 14])
        from scripts.ci_units import validate_receipt
        self.assertTrue(validate_receipt(receipt))

    def test_shard_rejects_wrong_global_occurrence_even_when_raw_id_matches(self):
        completed, receipt = self.run_runner("""
import unittest
class Fixture(unittest.TestCase):
    def test_ok(self): pass
def load_tests(loader, tests, pattern):
    return unittest.TestSuite([Fixture('test_ok') for _ in range(15)])
""", shard_index=4, shard_count=5)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        receipt['outcomes'][0]['occurrence_id'] = 8  # Same raw ID, wrong shard.
        from scripts.ci_units import validate_receipt
        with self.assertRaisesRegex(ValueError, 'occurrence|shard'):
            validate_receipt(receipt)

    def test_shard_partition_is_deterministic_and_has_no_gaps_or_overlap(self):
        source = """
import unittest
class Fixture(unittest.TestCase):
    def test_ok(self): pass
def load_tests(loader, tests, pattern):
    return unittest.TestSuite([Fixture('test_ok') for _ in range(17)])
"""
        first = [self.run_runner(source, shard_index=index, shard_count=5)
                 for index in range(5)]
        second = [self.run_runner(source, shard_index=index, shard_count=5)
                  for index in range(5)]
        for (result, left), (repeat_result, right) in zip(first, second):
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(repeat_result.returncode, 0, repeat_result.stderr)
            self.assertEqual(left['expected_occurrences'], right['expected_occurrences'])
            self.assertEqual([x['occurrence_id'] for x in left['outcomes']],
                             [x['occurrence_id'] for x in right['outcomes']])
        expected = [item['occurrence_id'] for _, receipt in first
                    for item in receipt['expected_occurrences']]
        self.assertEqual(sorted(expected), list(range(17)))
        self.assertEqual(len(expected), len(set(expected)))

    def test_setup_class_skip_accounts_for_each_discovered_case(self):
        completed, receipt = self.run_runner("""
import unittest
class Fixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls): raise unittest.SkipTest('unavailable feature')
    def test_one(self): pass
    def test_two(self): pass
""")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(len(receipt['outcomes']), 2)
        self.assertTrue(all(x['outcome'] == 'skipped' for x in receipt['outcomes']))

    def test_setup_class_failure_is_failed_receipt(self):
        completed, receipt = self.run_runner('''
import unittest

class Fixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raise RuntimeError("fixture setup failed")

    def test_never_runs(self):
        pass
''')
        self.assertNotEqual(completed.returncode, 0)
        self.assertFalse(receipt['passed'])
        self.assertFalse(receipt['complete'])
        self.assertTrue(receipt['fixture_events'])

    def test_loader_error_is_failed_receipt(self):
        completed, receipt = self.run_runner('raise RuntimeError("import failed")\n')
        self.assertNotEqual(completed.returncode, 0)
        self.assertFalse(receipt['passed'])
        self.assertTrue(receipt['loader_errors'])


class DivisionTests(unittest.TestCase):
    NAMES = [f'test_{module}.Case{case}.test_{number}'
             for module in 'abcdefgh' for case in range(3) for number in range(4)]

    def loads(self, times, count=4):
        from scripts.ci_units import costs, divide
        owner = divide(self.NAMES, count, times)
        self.assertEqual(len(owner), len(self.NAMES))
        self.assertEqual(owner, divide(list(self.NAMES), count, dict(times)))
        cost = costs(self.NAMES, times)
        return owner, [sum(cost[index] for index, shard in enumerate(owner) if shard == wanted) for wanted in range(count)]

    def test_time_decides_and_modules_stay_whole_unless_they_are_long(self):
        times = {'test_a': 60, 'test_b': 20, 'test_c': 20, 'test_a.Case1.test_2': 15}
        owner, loads = self.loads(times)
        self.assertLess(max(loads), 1.1 * sum(loads) / 4)
        shards = {}
        for name, shard in zip(self.NAMES, owner):
            shards.setdefault(name.split('.')[0], set()).add(shard)
        self.assertEqual({module for module, used in shards.items() if len(used) > 1}, {'test_a', 'test_b', 'test_c'})

    def test_stale_or_absent_times_still_give_every_shard_tests(self):
        for times in ({}, {'test_gone': 900, 'test_gone.Case.test_x': 50}, {'test_a': 1, 'test_a.Case0.test_0': 40}):
            with self.subTest(times):
                self.assertEqual(set(self.loads(times)[0]), set(range(4)))

    def test_service_builds_once_without_pinning_other_classes_or_losing_duplicates(self):
        from scripts.ci_units import divide
        service = [f'test_http_service.ServiceTests.test_{i}' for i in range(32)]
        service.append(service[0])
        others = [f'test_http_service.OtherTests.test_{i}' for i in range(96)]
        names = service + others
        times = {'test_http_service': 88, service[1]: 50}
        for count in (4, 48):
            with self.subTest(count=count):
                owner = divide(names, count, times)
                self.assertEqual(len(owner), len(names))
                self.assertEqual(len(set(owner[:len(service)])), 1)
                self.assertGreater(len(set(owner[len(service):])), 1)
                self.assertEqual(set(owner), set(range(count)))
                self.assertEqual(owner, divide(names, count, times))

    def test_shared_build_classes_exist_and_each_uses_one_shard(self):
        from scripts.ci_units import SHARED_FIXTURES, divide, load_times
        # Both plans share a process-local cache, and each hashed configuration
        # fixture builds both reference executables.
        self.assertIn('test_ci_sharding.CorpusShardInventoryTests', SHARED_FIXTURES)
        self.assertIn('test_config_hashed.HashedConfigTests', SHARED_FIXTURES)
        # These classes compile one or more programs in setUpClass.
        self.assertIn('test_csv_counts.CsvCountsTests', SHARED_FIXTURES)
        self.assertIn('test_kv_benchmark.WorkloadTests', SHARED_FIXTURES)
        self.assertIn('test_search.SearchTests', SHARED_FIXTURES)
        # One checked map fixture, one toolchain cache and one client build.
        self.assertIn('test_map_compaction.MapCompactionTests', SHARED_FIXTURES)
        self.assertIn('test_standard_programs.StandardProgramTests', SHARED_FIXTURES)
        self.assertIn('test_tls.ClientTests', SHARED_FIXTURES)
        # Read the method names without loading a compiler or running a fixture.
        names = []
        groups = {}
        for fixture in sorted(SHARED_FIXTURES):
            module, cls = fixture.split('.')
            tree = ast.parse((ROOT / 'tests' / f'{module}.py').read_text(encoding='utf-8'))
            methods = [method.name for case in tree.body if isinstance(case, ast.ClassDef) and case.name == cls
                       for method in case.body if isinstance(method, ast.FunctionDef) and method.name.startswith('test_')]
            self.assertGreater(len(methods), 1, fixture)
            groups[fixture] = range(len(names), len(names) + len(methods))
            names.extend(f'{fixture}.{method}' for method in methods)
        names.extend(f'test_other_{i}.Other.test_case' for i in range(48))
        owner = divide(names, 48, load_times())
        for fixture, indices in groups.items():
            self.assertEqual(len({owner[i] for i in indices}), 1, fixture)
        self.assertEqual(set(owner), set(range(48)))

    def test_stale_times_are_reported_in_proportion(self):
        from scripts.ci_units import stale_times

        def receipts(**seconds):
            return [{'outcomes': [{'raw_id': f'{module}.Case.test_x', 'seconds': spent}]} for module, spent in seconds.items()]
        times = {'test_a': 60, 'test_b': 30}
        # A runner that is twice as slow for every test is no reason to refresh, and neither are receipts without times.
        self.assertIsNone(stale_times(receipts(test_a=120, test_b=60), times))
        self.assertIsNone(stale_times(receipts(test_a=None), times))
        self.assertIn('test_new (90 s, listed as 3 s)', stale_times(receipts(test_a=60, test_b=30, test_new=90), times))

    def test_an_unusable_file_counts_as_no_times(self):
        from scripts.ci_units import TIMES, load_times
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / TIMES
            path.parent.mkdir()
            for text, expected in (('[1]', {}), ('{"test_a": "x"}', {}), ('{"test_a": NaN, "test_b": -1, "test_c": 7}',
                                                                            {'test_c': 7})):
                path.write_text(text)
                self.assertEqual(load_times(folder), expected)


if __name__ == '__main__':
    unittest.main()
