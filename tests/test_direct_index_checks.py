"""An index is checked once and a range twice: unsigned comparisons reject negatives too."""
from pathlib import Path
import json
import tempfile
import unittest
from unittest import mock

from crank_lang.backends.direct_wasm import direct_wasm
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir import lower
from crank_lang.interpreter.runtime import Cell, Interpreter
import test_direct_wasm as scalar
from tools.profiling import wasm_instruction_profile as profile

SOURCE = """
fn pick(bytes: []u8, index: i32) -> u8 { return bytes[index] }
fn wide(bytes: []u8, index: i64) -> u8 { return bytes[index] }
fn scan(bytes: []u8, from: i32) -> u8 {
    mut last: u8 = 0
    mut i = from
    while i < from + 1 { last = bytes[i]  i += 1 }
    return last
}
export extern "C" fn array_at(index: i32) -> i32 { let values = [3]i32 {10, 20, 30}  return values[index] }
export extern "C" fn slice_at(index: i32) -> u8 { let data = [3]u8 {1, 2, 3}  return pick(data, index) }
export extern "C" fn wide_at(index: i64) -> u8 { let data = [3]u8 {1, 2, 3}  return wide(data, index) }
export extern "C" fn loop_at(index: i32) -> u8 { let data = [3]u8 {1, 2, 3}  return scan(data, index) }
export extern "C" fn store_at(index: i32) -> i32 { mut values = [3]i32 {10, 20, 30}  values[index] = 7  return values[0] }
fn within(values: [4]i32) -> i32 {
    mut sum = 0
    mut i: usize = 0
    while i < 4 { sum += values[i] + values[i]  i += 1 }
    return sum
}
fn beyond(values: [4]i32) -> i32 {
    mut sum = 0
    mut i: usize = 0
    while i < 5 { sum += values[i] + values[i]  i += 1 }
    return sum
}
fn rewound(values: [4]i32) -> i32 {
    mut sum = 0
    mut i: usize = 0
    while i < 4 { sum += values[i]  i += 3  sum += values[i]  }
    return sum
}
fn span(bytes: []u8, from: i64, to: i64) -> usize { let part = bytes[from..to]  return part.len }
fn same(bytes: []u8, from: i64, to: i64, other: []u8) -> bool { return bytes[from..to] == other }
export extern "C" fn span_at(from: i64, to: i64) -> usize { let data = [3]u8 {1, 2, 3}  return span(data, from, to) }
export extern "C" fn same_at(from: i64, to: i64) -> i32 {
    let data = [3]u8 {1, 2, 3}
    if same(data, from, to, data) { return 1 }
    return 0
}
export extern "C" fn within_at(seed: i32) -> i32 { let values = [4]i32 {seed, 2, 3, 4}  return within(values) }
export extern "C" fn beyond_at(seed: i32) -> i32 { let values = [4]i32 {seed, 2, 3, 4}  return beyond(values) }
export extern "C" fn rewound_at(seed: i32) -> i32 { let values = [4]i32 {seed, 2, 3, 4}  return rewound(values) }
"""
I32 = (-(1 << 31), -3, -1, 0, 2, 3, (1 << 31) - 2)
I64 = (-(1 << 63), -(1 << 32), -1, 0, 2, 3, 1 << 32, (1 << 63) - 1)


class IndexCheckTests(unittest.TestCase):
    execute = scalar.DirectWasmTests.execute

    @classmethod
    def setUpClass(cls):
        cls.ir = lower(scalar.DirectWasmTests.checked(cls(), SOURCE))

    def test_each_index_has_one_guard(self):
        backend = DirectWasmBackend(self.ir, inline_calls=False)
        # Count what the emitter writes: scan's step is one its loop condition decides.
        with mock.patch.object(direct_wasm, 'drop_decided_checks', lambda code, arity: code):
            binary, _ = backend.generate()
        _, blocks, _ = profile.instrument(binary, backend.stack_global)
        # A range has two, for its order and for its end.
        # scan also checks its two additions; store_at's literal index needs no check.
        expected = {'pick': 1, 'wide': 1, 'scan': 3, 'array_at': 1, 'store_at': 1, 'span': 2, 'same': 2}
        for name, count in expected.items():
            with self.subTest(function=name):
                guards = sum(block['classes']['trap_guard'] for block in blocks
                             if block['function'] == backend.functions[name])
                self.assertEqual(guards, count)

    def test_a_literal_loop_bound_within_a_fixed_array_needs_no_guard(self):
        backend = DirectWasmBackend(self.ir, inline_calls=False)
        # Count what the typed proofs leave, before Wasm intervals drop more.
        with mock.patch.object(direct_wasm, 'drop_decided_checks', lambda code, arity: code):
            binary, _ = backend.generate()
        _, blocks, _ = profile.instrument(binary, backend.stack_global)
        guards = {name: sum(block['classes']['trap_guard'] for block in blocks
                            if block['function'] == backend.functions[name])
                  for name in ('within', 'beyond', 'rewound')}
        # A bound past the array keeps both checks; a write to the index restores one.
        self.assertEqual(guards['beyond'], guards['within'] + 2)
        self.assertEqual(guards['rewound'], guards['within'] + 2)

    def test_out_of_range_indexes_trap_like_the_interpreter(self):
        vectors = [(name, [index]) for name in ('array_at', 'slice_at', 'loop_at', 'store_at', 'within_at', 'beyond_at', 'rewound_at')
                   for index in I32]
        vectors += [('wide_at', [index]) for index in I64]
        vectors += [(name, [start, end]) for name in ('span_at', 'same_at') for start in I64 for end in I64]
        vm, cases, wanted = Interpreter(self.ir, limit=100000), [], []
        for name, args in vectors:
            fn = self.ir.functions[self.ir.exports[name]]
            try:
                value = vm.invoke(fn, {p.value: Cell(arg) for p, arg in zip(fn.attrs['params'], args, strict=True)})
                wanted.append({'value': str(value)})
            except Fault:
                wanted.append({'trap': True})
            cases.append((name, [str(arg) for arg in args]))
        self.assertEqual(sum('trap' in item for item in wanted), 5 * 4 + 6 + 7 + 7 + 2 + 2 * (64 - 6))
        with tempfile.TemporaryDirectory() as temp:
            binary, manifest = DirectWasmBackend(self.ir).generate()
            (Path(temp) / 'module.wasm').write_bytes(binary)
            (Path(temp) / 'module.json').write_text(json.dumps(manifest))
            self.assertEqual(self.execute(Path(temp), cases), wanted)


if __name__ == '__main__':
    unittest.main()
