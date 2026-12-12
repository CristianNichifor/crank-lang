import io
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools.checks import conformance
from scripts import ci_verify, verify_parallel
from scripts.ci_aggregate import SHARD_COUNTS


def shard_report(name, index, count, **changes):
    report = {'format': 'unified.conformance.v2', 'phase': name, 'shard_index': index,
              'shard_count': count, 'complete': True, 'passed': 1, 'total': 1,
              'results': [{'case': 'x', 'passed': True}]}
    report.update(changes)
    return report


class OutputDirectoryTests(unittest.TestCase):
    def test_full_gate_keeps_historical_directory(self):
        self.assertEqual(conformance.default_output_dir(), ROOT / 'outputs' / 'conformance')

    def test_phases_and_shards_have_private_directories(self):
        directories = [conformance.default_output_dir(*shard) for shard in verify_parallel.plan('all')]
        directories += [conformance.default_output_dir('units'), conformance.default_output_dir('corpus')]
        self.assertEqual(len(set(directories)), len(directories))
        self.assertNotIn(conformance.default_output_dir(), directories)
        self.assertEqual(conformance.default_output_dir('units', 2, 5).name, 'units-shard-2-of-5')

    def test_ci_phase_commands_keep_the_uploaded_evidence_path(self):
        for phase in ('conformance', 'units', 'corpus'):
            command = ci_verify.COMMANDS[phase][0]
            self.assertEqual(command[command.index('--output-dir') + 1], 'outputs/conformance')


class ParallelPlanTests(unittest.TestCase):
    def test_plan_matches_ci_shard_counts(self):
        shards = verify_parallel.plan('all')
        self.assertEqual(len(shards), sum(SHARD_COUNTS.values()))
        for name, count in SHARD_COUNTS.items():
            self.assertEqual([i for phase, i, n in shards if phase == name and n == count], list(range(count)))
        self.assertEqual({phase for phase, _, _ in verify_parallel.plan('units')}, {'units'})
        with self.assertRaises(ValueError):
            verify_parallel.plan('wasmtime')

    def test_failed_missing_or_mismatched_shards_are_rejected(self):
        shards = [('corpus', 0, 4), ('corpus', 1, 4)]
        cases = {
            'missing': None,
            'identity': shard_report('corpus', 0, 4),
            'failed': shard_report('corpus', 1, 4, results=[{'case': 'x', 'passed': False}]),
            'incomplete': shard_report('corpus', 1, 4, complete=False),
        }
        for label, second in cases.items():
            with self.subTest(label):
                errors = verify_parallel.validate_reports(shards, [shard_report('corpus', 0, 4), second])
                self.assertTrue(any('corpus 2/4' in error for error in errors), errors)

    def test_partial_shard_set_fails_union_validation(self):
        report = shard_report('corpus', 0, 4, planned_tasks=['t'], attempted_tasks=['t'],
                              completed_tasks=['t'], planned_operations=['o'],
                              attempted_operations=['o'], completed_operations=['o'])
        errors = verify_parallel.validate_reports([('corpus', 0, 4)], [report])
        self.assertTrue(errors)

    def test_cli_rejects_explicit_shards_with_parallel(self):
        result = subprocess.run([sys.executable, str(ROOT / 'crank'), 'verify', '--parallel',
                                 '--shard-index', '0', '--shard-count', '5'],
                                cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('--parallel', result.stderr + result.stdout)


if __name__ == '__main__':
    unittest.main()
