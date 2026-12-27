"""The optional four-way native comparison checks all programs before timing."""
from pathlib import Path
import unittest
from unittest.mock import patch

from tools.bench import benchmark_competitor_ports as ports


class CompetitorPortsTests(unittest.TestCase):
    def test_builds_use_the_executables_checked_by_the_runner(self):
        dest = Path('result')
        commands = ports.build_commands(dest, 'blood', 'goose')
        self.assertEqual(tuple(commands), ports.RUNNERS)
        for key in ('c', 'blood', 'goose'):
            args = commands[key]
            self.assertEqual(args[args.index('-o') + 1], str(ports.programs.artifact(dest, key)))
        self.assertIn('--release', commands['blood'])

    def test_rejection_mismatch_stops_before_timing(self):
        cases = [ports.programs.Case('small', b'3', b'ok'), ports.programs.Case('empty', b'', b'error', 1)]
        with patch.object(ports.programs, 'execute', side_effect=[None] * 7 + [ValueError('bad status')]), \
             patch.object(ports.programs, 'round_orders') as orders:
            with self.assertRaisesRegex(ValueError, 'bad status'):
                ports.compare(Path('dest'), cases)
            orders.assert_not_called()

    def test_paired_samples_and_summary(self):
        case = ports.programs.Case('small', b'3', b'ok')
        with patch.object(ports.programs, 'execute', return_value=({}, {'process_ms': 2.5})) as run, \
             patch.dict(ports.programs.NATIVE_ROUNDS, small=3):
            results = ports.compare(Path('dest'), [case])
        self.assertEqual(run.call_count, 4 * (1 + 3))
        self.assertEqual(results['small']['blood']['samples_ms'], [2.5] * 3)
        table = ports.markdown({'cases': ['small'], 'runtime': results,
                                'artifacts': {key: {'bytes': 1234} for key in ports.RUNNERS}})
        for key in ports.RUNNERS:
            self.assertIn(f'| small | {key} | 3 | 2.500 | 1.00x', table)
