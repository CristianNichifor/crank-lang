"""Arena benchmark corpus, source pins and untimed preflight contract."""
import base64
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from tools.bench import benchmark_config_arena as arena
from tools.bench import benchmark_config_hashed as hashed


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
            command = [Path(argument).as_posix() for argument in command]
            source = ('examples/config-arena-report.crk' if variant in ('unified-native', *arena.WASM)
                      else 'benchmarks/config-arena/main.')
            self.assertTrue(any(source in argument for argument in command), variant)
            self.assertFalse(any('benchmarks/config-hashed/config-hashed-report.crk' in argument for argument in command))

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
        for source in ('runtime/c/c_arena_runtime.h', 'crank_lang/semantics/arena_provenance.py', 'core/config.crk',
                       'core/map.crk', 'core/text.crk', 'crank_lang/tooling/benchmark_rss.py', 'crank_lang/tooling/benchmark_rss.c',
                       'tests/test_config_rss.py', 'tests/test_benchmark_rss.py',
                       'tests/test_config_arena_harness.py', 'tests/test_nested_arena_domains.py',
                       'tests/test_config_arena_index.py', 'tests/test_config_arena_ab.py',
                       'tests/test_config_arena_counters.py',
                       'benchmarks/config-arena/verify_wasm.mjs', 'crank_lang/backends/c/native_build.py', 'docs/internals/native-incremental.md',
                       'tests/test_readonly_owners.py', 'tests/test_owning_key_policies.py',
                       'examples/owning-key-policies.crk'):
            self.assertIn(source, pins)
            self.assertEqual(pins[source], arena.sha((arena.ROOT / source).read_bytes()))

    def test_native_cache_observation_records_real_reuse_and_rejects_bad_receipts(self):
        record={'format':'unified.native-objects.v1','units':[
            {'module':'runtime','reused':True},
            {'module':'entry','reused':False},
            {'module':'module:main','reused':True}]}
        raw=json.dumps(record).encode()
        with patch.object(Path,'read_bytes',return_value=raw):
            observed=arena.native_build_cache(Path('/unused'))
        self.assertEqual((observed['hits'],observed['misses']),(2,1))
        self.assertEqual(observed['receipt_sha256'],arena.sha(raw))
        self.assertEqual(observed['units'],record['units'])
        for invalid in ({'format':'old','units':record['units']},
                        {'format':record['format'],'units':[]},
                        {'format':record['format'],'units':[{'reused':1}]}):
            with self.subTest(invalid=invalid), patch.object(Path,'read_bytes',return_value=json.dumps(invalid).encode()):
                with self.assertRaises(AssertionError):arena.native_build_cache(Path('/unused'))

    def test_historical_render_keeps_its_build_method(self):
        report={'rounds':3,'artifacts':{'unified-native':{'bytes':1}},
                'build_samples':[{'variant':'unified-native','ms':1}],
                'workloads':{},'samples':[],'wasm_memory':{}}
        self.assertIn('Full build ms',arena.render(report))
        report.update(native_build_method='warm incremental + relink',native_build_cache=[{'round':0,'hits':2,'misses':0}])
        rendered=arena.render(report)
        self.assertIn('Build invocation ms',rendered)
        self.assertIn('not cold/full recompilation',rendered)
        self.assertIn('| 1 | 2 | 0 |',rendered)


if __name__ == '__main__':
    unittest.main()
