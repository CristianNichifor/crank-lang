"""Subprocess contracts for the structured unittest phase receipt."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).parents[1]


class StructuredUnitRunnerTests(unittest.TestCase):
    def run_runner(self, source):
        with tempfile.TemporaryDirectory() as temporary:
            tests = Path(temporary) / 'tests'
            tests.mkdir()
            (tests / 'test_fixture.py').write_text(source)
            receipt = Path(temporary) / 'unit.json'
            completed = subprocess.run(
                [sys.executable, str(ROOT / 'scripts' / 'ci_units.py'),
                 '--tests', str(tests), '--receipt', str(receipt)],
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


if __name__ == '__main__':
    unittest.main()
