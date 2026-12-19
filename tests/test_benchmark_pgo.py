"""PGO measurements are paired, checked and separate from the native compiler."""
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from tools.bench import benchmark_pgo as pgo


class PgoTests(unittest.TestCase):
    def test_paired_runs_alternate_and_use_median_of_ratios(self):
        binaries = {'plain': Path('plain'), 'pgo': Path('pgo')}
        with patch.object(pgo, 'checked_run', side_effect=[10, 5, 40, 20]) as run:
            report = pgo.paired(binaries, None, 2)
        self.assertEqual([call.args[0].name for call in run.call_args_list],
                         ['plain', 'pgo', 'pgo', 'plain'])
        self.assertEqual(report['median_pgo_over_plain'], 1.25)
        for count in [-2, 0, 1, 3]:
            with self.assertRaises(ValueError):
                pgo.paired(binaries, None, count)

    def test_discard_wrong_results_and_profile_runtime_errors(self):
        case = pgo.programs.Case('sample', b'in', b'ok')
        for status, output, error in [(1, b'ok', b''), (0, b'wrong', b''), (0, b'ok', b'profile error')]:
            result = subprocess.CompletedProcess([], status, stdout=output, stderr=error)
            with patch.object(pgo.programs, 'command', return_value=result):
                with self.assertRaises((ValueError, RuntimeError)):
                    pgo.checked_run(Path('collector'), case)
