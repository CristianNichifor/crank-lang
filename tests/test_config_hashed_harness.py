"""Untimed contract checks for the hashed-parser benchmark harness."""
from pathlib import Path
import unittest
from unittest.mock import patch

from tools.bench import benchmark_config as linear
from tools.bench import benchmark_config_hashed as hashed


class HashedHarnessTests(unittest.TestCase):
    def test_memory_limits_decode_actual_memory_section(self):
        header = b'\0asm\x01\0\0\0'
        growable = hashed.memory_limits(header + b'\x05\x03\x01\x00\x02')
        fixed = hashed.memory_limits(header + b'\x05\x04\x01\x01\x40\x40')
        self.assertEqual(growable['initial_pages'], 2)
        self.assertIsNone(growable['maximum_pages'])
        self.assertEqual(fixed['initial_pages'], 64)
        self.assertEqual(fixed['maximum_bytes'], 64 * 65536)
        with self.assertRaises(ValueError):
            hashed.memory_limits(header + b'\x05\x03\x01\x02\x02')

    def test_workloads_are_the_frozen_linear_inputs(self):
        self.assertEqual(hashed.workloads(), linear.workloads())

    def test_commands_use_only_hashed_sources(self):
        tools = {name: name for name in ('clang', 'rustc', 'go', 'zig', 'node')}
        commands = hashed.build_commands(Path('/tmp/hashed-harness-test'), tools)
        self.assertEqual(set(commands), set(linear.build_commands(Path('/tmp/unused'), tools)))
        for name, command in commands.items():
            source = 'benchmarks/config-hashed/config-hashed-report.crk' if name in ('unified-native', *hashed.WASM) else 'benchmarks/config-hashed/main.'
            command = [Path(arg).as_posix() for arg in command]
            self.assertTrue(any(source in arg for arg in command), name)
            self.assertFalse(any('benchmarks/config/config-report.crk' in arg or 'benchmarks/config/main.' in arg for arg in command))

    def test_collision_cases_and_failure_precedence(self):
        cases = hashed.collision_cases()
        self.assertEqual([expect[0] for _, expect in cases], [0, 1, 1])
        self.assertIn(b'duplicate-key', cases[1][1][1])
        self.assertIn(b'invalid-escape', cases[2][1][1])
        lines = cases[0][0].splitlines()[1:]
        self.assertEqual(len(lines), 240)
        for line in lines:
            key = line.split(b'=', 1)[0]
            self.assertEqual(hashed.text_hash(b'collision\0' + key) % 1024, 0)
        self.assertTrue(all(hashed.oracle(wire) == expected for wire, expected in cases))

    def test_verify_checks_fourth_calls_without_publishing_timings(self):
        variants = {'unified-native': [], 'direct-wasm': [], 'clang-wasm': [], 'c': [], 'rust': [], 'go': [], 'zig': []}
        cases = {b'input': (0, b'ok')}
        data = {size: (b'input', (0, b'ok')) for size in ('small', 'medium', 'large')}
        with patch.object(hashed, 'build_commands', return_value=variants), \
             patch.object(hashed, 'verification_cases', return_value=cases), \
             patch.object(hashed, 'workloads', return_value=data), \
             patch.object(hashed, 'execute') as execute:
            counts = hashed.verify(Path('/tmp/unused'), {})
        self.assertEqual(counts['direct-wasm'], 13)
        self.assertEqual(counts['c'], 1)
        self.assertEqual(sum(call.args[-1] == 3 for call in execute.call_args_list if len(call.args) == 6), 6)


if __name__ == '__main__':
    unittest.main()
