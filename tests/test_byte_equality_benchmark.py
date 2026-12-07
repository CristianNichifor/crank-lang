"""Byte equality experiment protocol and untimed runtime checks; no timing samples."""
import copy
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import benchmark_byte_equality as b
from wasm_binary import OP, const, memory_op, memory_copy


@contextmanager
def evidence_directory():
    root = b.ROOT / 'outputs' / 'byte-equality-harness' / 'tests'
    root.mkdir(parents=True, exist_ok=True)
    yield tempfile.mkdtemp(dir=root)


class ByteEqualityHarnessTests(unittest.TestCase):
    def test_instruction_decoder_skips_immediates_and_rejects_unknown_or_truncated(self):
        code = const(0x28, 'i32') + const(0xfc, 'i64') + memory_op('i32.load', offset=0x29) + memory_copy()
        self.assertEqual(b.instruction_counts(code),
                         {'i32.const': 1, 'i64.const': 1, 'i32.load': 1, 'memory.copy': 1})
        for bad in (b'\xff', OP['i32.const'], OP['f64.const'] + b'\x00', b'\xfc\x0f'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                b.instruction_counts(bad)

    def test_nine_round_pairs_are_adjacent_deterministic_and_balanced(self):
        jobs = b.jobs()
        self.assertEqual(jobs, b.jobs())
        self.assertEqual(len(jobs), 108)
        for index in range(0, len(jobs), 2):
            first, second = jobs[index:index + 2]
            self.assertEqual(first[:3], second[:3])
            self.assertEqual({first[3], second[3]}, set(b.VARIANTS))
        for mode in ('first', 'fourth'):
            for function in b.FUNCTIONS:
                group = [jobs[i][3] for i in range(0, len(jobs), 2) if jobs[i][1:3] == (mode, function)]
                self.assertEqual(len(group), 9)
                self.assertIn(group.count('baseline'), (4, 5))

    def samples(self):
        return [{'round': r, 'mode': mode, 'function': function, 'variant': variant,
                 'records': [{'timed': True, 'guest_ms': float(r + 1) * (1 if variant == 'baseline' else 0.5)}]}
                for r, mode, function, variant in b.jobs()]

    def test_statistics_keep_round_function_mode_pairs_and_raw_values(self):
        rows = b.paired_results(self.samples())
        self.assertEqual(len(rows), 6)
        for row in rows:
            self.assertEqual(len(row['pairs']), 9)
            self.assertEqual(row['delta_ms'], {'median': -2.5, 'min': -4.5, 'max': -0.5})
            self.assertEqual(row['ratio'], {'median': 0.5, 'min': 0.5, 'max': 0.5})
        zero = self.samples()
        for sample in zero:
            if sample['variant'] == 'baseline': sample['records'][0]['guest_ms'] = 0
        self.assertTrue(all(row['ratio'] is None for row in b.paired_results(zero)))
        for change in ('missing', 'duplicate', 'missing-whole-pair', 'two-timed-calls'):
            samples = self.samples()
            if change == 'missing': samples.pop()
            elif change == 'duplicate': samples[-1] = samples[0]
            elif change == 'missing-whole-pair': samples = samples[2:]
            else: samples[0]['records'] *= 2
            with self.subTest(change=change), self.assertRaises(AssertionError):
                b.paired_results(samples)

    def proof_fixture(self, directory):
        helper = {'left': '[]u8', 'right': '[]u8', 'locals': ['i32', 'i64', 'i64'],
                  'code_sha256': 'before', 'instructions': {'i32.load': 2}}
        before = {'helpers': {'7': helper}, 'bodies': {'0': 'unchanged', '7': 'before'},
                  'non_body_sha256': 'same', 'read_kernel_audit': {'checked': True}}
        after = copy.deepcopy(before)
        after['helpers']['7'].update(locals=helper['locals'] + ['i32', 'i32'], code_sha256='after')
        after['bodies']['7'] = 'after'
        artifacts = {v: {'module.wasm': {'sha256': v}, 'module.json': 'same',
                        'module.ir.json': 'same', 'memory_limits': 'same'} for v in b.VARIANTS}
        return before, after, artifacts

    def test_noop_guard_requires_only_exact_helper_change(self):
        with evidence_directory() as temporary:
            dest = Path(temporary)
            for variant in b.VARIANTS: (dest / variant).mkdir()
            for mutation in (None, 'selection', 'locals', 'helper', 'binary', 'abi', 'other-body', 'section', 'audit'):
                before, after, artifacts = self.proof_fixture(dest)
                row = after['helpers']['7']
                if mutation == 'selection': row['left'] = 'str'
                elif mutation == 'locals': row['locals'] = []
                elif mutation == 'helper': after['bodies']['7'] = 'before'
                elif mutation == 'binary': artifacts['candidate']['module.wasm'] = artifacts['baseline']['module.wasm']
                elif mutation == 'abi': artifacts['candidate']['module.json'] = 'changed'
                elif mutation == 'other-body': after['bodies']['0'] = 'changed'
                elif mutation == 'section': after['non_body_sha256'] = 'changed'
                elif mutation == 'audit': after['read_kernel_audit'] = {}
                b.write_json(dest / 'baseline/diagnostics.json', before)
                b.write_json(dest / 'candidate/diagnostics.json', after)
                with self.subTest(mutation=mutation):
                    if mutation is None: b.require_exercised(dest, artifacts)
                    else:
                        with self.assertRaises(AssertionError): b.require_exercised(dest, artifacts)

    def test_evidence_directory_requires_persistent_outputs(self):
        b.require_output_directory(b.ROOT / 'outputs' / 'byte-equality-test')
        with self.assertRaisesRegex(ValueError, 'persistent ignored outputs'):
            b.require_output_directory(Path('/tmp/byte-equality-test'))

    def test_measure_requires_quiet_clearance_and_clean_verified_freeze_before_clocks(self):
        with evidence_directory() as temporary:
            dest = Path(temporary)
            record = {'source_state': {'dirty': ''}, 'iterations': 10000}
            b.write_json(dest / 'verification.json', record)
            with patch.object(b.time, 'perf_counter_ns', side_effect=AssertionError('clock')), \
                 patch.object(b, 'assert_unchanged', side_effect=AssertionError('tool access')):
                with self.assertRaisesRegex(ValueError, 'quiet-window'):
                    b.measure(dest, 10000, None)
                with patch.object(b, 'state', return_value={'dirty': 'modified'}):
                    with self.assertRaisesRegex(ValueError, 'clean'):
                        b.measure(dest, 10000, 'owner clearance now')
                record['source_state']['dirty'] = 'verified dirty'
                b.write_json(dest / 'verification.json', record)
                with patch.object(b, 'state', return_value={'dirty': ''}):
                    with self.assertRaisesRegex(ValueError, 'clean'):
                        b.measure(dest, 10000, 'owner clearance now')

    def test_drift_guard_pins_source_snapshot_tools_runtime_and_artifacts(self):
        record = {'source_state': {}, 'snapshot_pins': {}, 'tools': {}, 'wasmtime': {}, 'artifacts': {}}
        for changed in ('source', 'snapshot', 'tool', 'runtime', 'artifact'):
            with self.subTest(changed=changed), \
                 patch.object(b, 'state', return_value={'changed': True} if changed == 'source' else {}), \
                 patch.object(b.support, 'pins', return_value={'changed': True} if changed == 'snapshot' else {}), \
                 patch.object(b.support, 'tool_pins', return_value={'changed': True} if changed == 'tool' else {}), \
                 patch.object(b, 'tool_paths', return_value={'wasmtime_python': '/unused'}), \
                 patch.object(b, 'wasmtime_identity', return_value={'changed': True} if changed == 'runtime' else {}), \
                 patch.object(b, 'inventory', return_value={'changed': True} if changed == 'artifact' else {}):
                with self.assertRaises(AssertionError): b.assert_unchanged(Path('/unused'), record)

    def test_measurement_protocol_with_synthetic_results_only(self):
        calls, rss_calls = [], []
        def fake_execute(dest, variant, function, count, warmups, timed, tools):
            calls.append((variant, function, warmups, timed))
            return {'records': [{'timed': True, 'guest_ms': 1.0 if variant == 'baseline' else 0.5}]}
        def fake_rss(command, **kwargs):
            rss_calls.append(command)
            function = command[-1]
            metadata = {'compile_ms': None, 'instantiate_ms': None, 'consumed_bytes': 0}
            item = {'call': 0, 'warmup': False, 'timed': False, 'guest_ms': None,
                    'value': str(b.borrowing.expected(function, 10000)),
                    'guest_stdout': b.borrowing.MARKERS, 'consumed_bytes': 0}
            stdout = ('BORROW_META ' + json.dumps(metadata) + '\nBORROW_RECORD ' + json.dumps(item) + '\n').encode()
            return SimpleNamespace(returncode=0, stdout=stdout, stderr=b'', peak_rss_kib=123)
        with evidence_directory() as temporary:
            dest = Path(temporary)
            artifacts = {v: {'module.wasm': {'bytes': 1}, 'memory_limits': {}} for v in b.VARIANTS}
            b.write_json(dest / 'verification.json', {'source_state': {'dirty': ''}, 'iterations': 10000,
                'tools': {'node': {'invocation': 'node'}}, 'artifacts': artifacts})
            with patch.object(b, 'state', return_value={'dirty': ''}), \
                 patch.object(b, 'assert_unchanged'), patch.object(b, 'execute', side_effect=fake_execute), \
                 patch.object(b.support, 'prepare_rss', return_value={'unit_fixture': True}), \
                 patch.object(b.support, 'check_rss_collector'), \
                 patch.object(b.borrowing, 'host_snapshot', return_value={'unit_fixture': True}), \
                 patch.object(b.arena, 'run_with_peak_rss', side_effect=fake_rss), \
                 patch.object(b, 'runner_command', side_effect=lambda dest,v,f,*args:['node',v,f]), \
                 patch.object(b.time, 'perf_counter_ns', side_effect=AssertionError('unit test clock')):
                result = b.measure(dest, 10000, 'synthetic protocol unit test, not permission for measurements')
            self.assertEqual(len(calls), 108)
            self.assertEqual({call[2] for call in calls}, {0, 3})
            self.assertTrue(all(call[3] for call in calls))
            self.assertEqual(len(rss_calls), 6)
            self.assertTrue(all(r['metadata']['compile_ms'] is None for r in result['rss']))
            self.assertEqual(result['rounds'], 9)
            self.assertEqual(len(result['paired_results']), 6)
            self.assertTrue((dest / 'raw.json').is_file())
            self.assertIn('Separate first-call', (dest / 'report.md').read_text())

    @unittest.skipUnless(shutil.which('node'), 'Node required for untimed integration')
    def test_real_onoff_artifacts_and_node_calls_without_clocks(self):
        with evidence_directory() as temporary:
            dest = Path(temporary)
            source = dest / 'source'; source.mkdir()
            for name in ('borrowing_wasm_runner.mjs', 'wasm-runtime.mjs'):
                shutil.copy2(b.ROOT / name, source / name)
            with patch.object(b.time, 'perf_counter_ns', side_effect=AssertionError('verification clock')):
                for variant in b.VARIANTS: b.build_variant(dest / variant, variant)
                b.require_exercised(dest, b.inventory(dest))
                for variant in b.VARIANTS:
                    for function in b.FUNCTIONS:
                        for count in (0, 1, 17):
                            result = b.execute(dest, variant, function, count, 3, False,
                                               {'node': shutil.which('node')})
                            self.assertIsNone(result['process_ms'])
                            self.assertEqual(len(result['records']), 4)

    def test_real_wasmtime_validation_is_explicit_and_untimed(self):
        python = os.environ.get('CRANK_WASMTIME_PYTHON')
        if not python or not Path(python).is_file():
            self.skipTest('Set CRANK_WASMTIME_PYTHON to the pinned Wasmtime environment')
        with evidence_directory() as temporary:
            dest = Path(temporary)
            for variant in b.VARIANTS:
                b.build_variant(dest / variant, variant)
                result = subprocess.run([python, b.ROOT / 'benchmark_byte_equality.py', '_wasmtime',
                    '--output-dir', dest / variant, '--iterations', '17'],
                    capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                records = json.loads(result.stdout)
                self.assertTrue(records)
                self.assertTrue(all(row['consumed_bytes'] == 0 for row in records))


if __name__ == '__main__':
    unittest.main()
