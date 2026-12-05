"""Arena benchmark corpus, source pins and untimed preflight contract."""
import base64
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

import benchmark_config_arena as arena
import benchmark_config_hashed as hashed


class ArenaHarnessTests(unittest.TestCase):
    def test_inputs_and_oracles_match_hashed_benchmark(self):
        self.assertEqual(arena.workloads(), hashed.workloads())
        self.assertEqual(arena.verification_cases(), hashed.verification_cases())
        self.assertEqual(len(arena.verification_cases()), 223)
        self.assertEqual(arena.verification_fingerprint(), hashed.verification_fingerprint())

    def test_commands_use_arena_sources_and_expected_variants(self):
        tools = dict.fromkeys(('clang', 'rustc', 'go', 'zig', 'node'), 'tool')
        commands = arena.build_commands(Path('/tmp/arena-harness-test'), tools)
        self.assertEqual(set(commands), {'unified-native', 'direct-wasm', 'clang-wasm', 'c', 'rust', 'go', 'zig'})
        for variant, command in commands.items():
            source = ('examples/config-arena-report.uni' if variant in ('unified-native', *arena.WASM)
                      else 'benchmarks/config-arena/main.')
            self.assertTrue(any(source in argument for argument in command), variant)
            self.assertFalse(any('examples/config-hashed-report.uni' in argument for argument in command))

    def test_preflight_has_checked_fourth_calls_without_timing(self):
        variants = dict.fromkeys(('unified-native', 'direct-wasm', 'clang-wasm', 'c', 'rust', 'go', 'zig'))
        cases = {b'x': (0, b'ok'), b'y': (1, b'bad')}
        workloads = {name: (b'x', cases[b'x']) for name in ('small', 'medium', 'large')}
        with patch.object(arena, 'build_commands', return_value=variants), \
             patch.object(arena, 'verification_cases', return_value=cases), \
             patch.object(arena, 'workloads', return_value=workloads), \
             patch.object(arena, 'verify_case') as verify_case, \
             patch.object(arena, 'execute', side_effect=AssertionError('timed path in preflight')):
            counts = arena.verify(Path('/unused'), {})
        self.assertEqual(counts['direct-wasm'], 14)
        self.assertEqual(counts['clang-wasm'], 14)
        self.assertEqual(counts['c'], 2)
        self.assertEqual(sum(call.args[-1] == 3 for call in verify_case.call_args_list if len(call.args) == 6), 6)

    def test_guest_preflight_rejects_bad_calls_and_incomplete_input(self):
        expected = (0, b'ok')
        good = {'status': 0, 'stdout_base64': base64.b64encode(b'ok').decode(), 'consumed_bytes': 1}
        for records in ([good], [good] * 4, [{**good, 'status': 1}] * 4,
                        [{**good, 'stdout_base64': ''}] * 4, [{**good, 'consumed_bytes': 0}] * 4):
            with self.subTest(records=records), patch.object(arena, 'command', return_value=
                    subprocess.CompletedProcess([], 0, json.dumps(records).encode(), b'')):
                if records == [good] * 4:
                    arena.verify_case(Path('/unused'), 'direct-wasm', {'node': 'node'}, b'x', expected, 3)
                else:
                    with self.assertRaises(AssertionError):
                        arena.verify_case(Path('/unused'), 'direct-wasm', {'node': 'node'}, b'x', expected, 3)

    def test_source_pins_include_domains_rss_and_arena_tests(self):
        pins = arena.sources()
        for source in ('c_arena_runtime.h', 'arena_provenance.py', 'core/config_arena.uni',
                       'core/map.uni', 'core/arena_text.uni', 'benchmark_rss.py', 'benchmark_rss.c',
                       'tests/test_config_rss.py', 'tests/test_benchmark_rss.py',
                       'tests/test_config_arena_harness.py', 'tests/test_nested_arena_domains.py',
                       'benchmarks/config-arena/verify_wasm.mjs'):
            self.assertIn(source, pins)
            self.assertEqual(pins[source], arena.sha((arena.ROOT / source).read_bytes()))


if __name__ == '__main__':
    unittest.main()
