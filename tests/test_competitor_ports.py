"""The optional four-way native comparison checks all programs before timing."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.bench import benchmark_competitor_ports as ports


class CompetitorPortsTests(unittest.TestCase):
    def test_builds_use_the_executables_checked_by_the_runner(self):
        dest = Path('result')
        commands = ports.build_commands(dest, 'blood', 'goose', 'hash-mix')
        self.assertIn('crank_hash_mix.main', commands['blood'])
        split = ports.build_commands(dest, 'blood', 'goose', 'split-once')
        self.assertIn('crank_split_once.main', split['blood'])
        self.assertEqual(Path(split['goose'][-1]).parent.name, 'split-once')
        self.assertEqual(tuple(commands), ports.RUNNERS)
        for key in ('c', 'blood', 'goose'):
            args = commands[key]
            self.assertEqual(args[args.index('-o') + 1], str(ports.programs.artifact(dest, key)))
        self.assertIn('--release', commands['blood'])

    def compare_mock_ports(self, execute):
        artifacts = {key: {'bytes': 1234} for key in ports.RUNNERS}
        with tempfile.TemporaryDirectory() as folder, patch.object(ports.subprocess, 'run'), \
             patch.object(ports.programs, 'hash_mix_output', return_value=b'ok'), \
             patch.object(ports.programs, 'execute', side_effect=execute), \
             patch.object(ports.programs, 'artifact_inventory', return_value=artifacts):
            return ports.compare(Path(folder), 'blood', 'goose')

    def test_mismatch_in_either_workload_stops_before_timing(self):
        for bad_case in ('empty-input', 'trailing-newline'):
            def execute(dest, runner, case, tools):
                if case.name == bad_case and runner == 'goose':
                    raise ValueError('bad status')
                return {}, {}

            with patch.object(ports.programs, 'round_orders') as orders:
                with self.assertRaisesRegex(ValueError, 'bad status'):
                    self.compare_mock_ports(execute)
                orders.assert_not_called()

    def test_paired_samples_and_full_coverage(self):
        def execute(dest, runner, case, tools):
            return {'status': case.status, 'stdout': case.stdout.decode('ascii')}, {'process_ms': 2.5}

        report = self.compare_mock_ports(execute)
        ports.require_complete(report, native_ports=True)
        for name, count in [('hash-mix', 12), ('split-once', 6)]:
            entry = report['workloads'][name]
            table = ports.markdown(name, entry)
            self.assertIn(f'All {count} cases', table)
            for key in ports.RUNNERS:
                self.assertIn(f'| small | {key} | 41 | 2.500 | 1.00x', table)
        split = report['workloads']['split-once']
        del split['checks']['edges']['blood']
        with self.assertRaisesRegex(ValueError, 'split-once/edges/blood'):
            ports.require_complete(report, native_ports=True)
        del split['inputs']['empty']
        with self.assertRaisesRegex(ValueError, 'Missing split-once oracle inputs'):
            ports.require_complete(report, native_ports=True)
        del report['workloads']['hash-mix']['runtime']['large']['goose']
        split['runtime']['medium']['blood']['samples_ms'].pop()
        with self.assertRaisesRegex(ValueError, 'hash-mix/large/goose/process_ms.*split-once/medium/blood'):
            ports.require_complete(report, native_ports=True)
