"""Small, clock-free controls for the optional hash-mix scaling diagnostic."""
from pathlib import Path
import unittest
from unittest.mock import patch

from tools.bench import benchmark_programs as programs


class LinearWorkload(unittest.TestCase):
    def test_equal_input_width_checked_outputs_balanced_pairs_and_inclusive_limits(self):
        calls = {}
        ratios = {'unified-release': 8.5, 'c': 11.5, 'go': 8.49, 'rust': 11.51}

        def execute(dest, key, case, tools):
            calls.setdefault(key, []).append(case.name)
            self.assertEqual(len(case.data), 10)
            self.assertEqual(case.stdout, str(int(case.data)).encode())
            self.assertEqual((case.status, case.stderr), (0, b''))
            scale = ratios.get(key, 10) if case.name == '10N' else 1
            if key in programs.WASM:
                return {}, {'guest_ms': scale, 'process_ms': 100}
            return {}, {'process_ms': scale}

        tools = dict.fromkeys(('zig', 'blood', 'goose'), 'installed')
        with patch.object(programs, 'hash_mix_output', side_effect=lambda n: str(n).encode()) as oracle, \
                patch.object(programs, 'execute', side_effect=execute):
            report = programs.linear_hash_mix(Path('hash-mix'), tools)
        self.assertEqual([call.args[0] for call in oracle.call_args_list], [5_000_000, 50_000_000])
        self.assertEqual(set(calls), {*programs.NATIVE, 'zig', 'blood', 'goose', *programs.WASM})
        for key, cell in report['engines'].items():
            self.assertEqual(cell['orders'].count(('N', '10N')), 5)
            self.assertEqual(cell['orders'].count(('10N', 'N')), 5)
            self.assertEqual(calls[key], ['N', '10N', *[size for order in cell['orders'] for size in order]])
            self.assertEqual(cell['ratios'], [ratios.get(key, 10)] * 10)
            self.assertEqual(cell['in_range'], key not in ('go', 'rust'))

    def test_late_wrong_output_and_invalid_timing_stop_the_diagnostic(self):
        with patch.object(programs, 'hash_mix_output', return_value=b'expected'):
            with patch.object(programs, 'execute', return_value=({}, {'process_ms': float('nan')})):
                with self.assertRaisesRegex(ValueError, 'invalid process_ms'):
                    programs.linear_hash_mix(Path('hash-mix'), {})
            with patch.object(programs, 'execute', side_effect=[
                    *[({}, {'process_ms': 1})] * 21, ValueError('wrong output')]):
                with self.assertRaisesRegex(ValueError, 'wrong output'):
                    programs.linear_hash_mix(Path('hash-mix'), {})

    def test_unrelated_workloads_cannot_start_linear_phase(self):
        with self.assertRaisesRegex(ValueError, 'hash-mix'):
            programs.run('linear', Path('unused'), 5, ['kv'])
