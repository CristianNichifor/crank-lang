"""An index is checked once: the unsigned length comparison rejects negatives too."""
from pathlib import Path
import json
import tempfile
import unittest

from direct_wasm import DirectWasmBackend
from frontend import Fault
from ir import lower
from runtime import Cell, Interpreter
import test_direct_wasm as scalar
import wasm_instruction_profile as profile

SOURCE = """
fn pick(bytes: []u8, index: i32) -> u8 { return bytes[index] }
fn wide(bytes: []u8, index: i64) -> u8 { return bytes[index] }
fn scan(bytes: []u8, from: i32) -> u8 {
    mut last: u8 = 0
    mut i = from
    while i < from + 1 { last = bytes[i]  i += 1 }
    return last
}
export fn array_at(index: i32) -> i32 { let values = [3]i32 {10, 20, 30}  return values[index] }
export fn slice_at(index: i32) -> u8 { let data = [3]u8 {1, 2, 3}  return pick(data, index) }
export fn wide_at(index: i64) -> u8 { let data = [3]u8 {1, 2, 3}  return wide(data, index) }
export fn loop_at(index: i32) -> u8 { let data = [3]u8 {1, 2, 3}  return scan(data, index) }
export fn store_at(index: i32) -> i32 { mut values = [3]i32 {10, 20, 30}  values[index] = 7  return values[0] }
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
        binary, _ = backend.generate()
        _, blocks, _ = profile.instrument(binary, backend.stack_global)
        # scan also checks its two additions; store_at indexes twice.
        expected = {'pick': 1, 'wide': 1, 'scan': 3, 'array_at': 1, 'store_at': 2}
        for name, count in expected.items():
            with self.subTest(function=name):
                guards = sum(block['classes']['trap_guard'] for block in blocks
                             if block['function'] == backend.functions[name])
                self.assertEqual(guards, count)

    def test_out_of_range_indexes_trap_like_the_interpreter(self):
        vectors = [(name, [index]) for name in ('array_at', 'slice_at', 'loop_at', 'store_at') for index in I32]
        vectors += [('wide_at', [index]) for index in I64]
        vm, cases, wanted = Interpreter(self.ir, limit=100000), [], []
        for name, args in vectors:
            fn = self.ir.functions[self.ir.exports[name]]
            try:
                value = vm.invoke(fn, {p.value: Cell(arg) for p, arg in zip(fn.attrs['params'], args, strict=True)})
                wanted.append({'value': str(value)})
            except Fault:
                wanted.append({'trap': True})
            cases.append((name, [str(arg) for arg in args]))
        self.assertEqual(sum('trap' in item for item in wanted), 5 * 4 + 6)
        with tempfile.TemporaryDirectory() as temp:
            binary, manifest = DirectWasmBackend(self.ir).generate()
            (Path(temp) / 'module.wasm').write_bytes(binary)
            (Path(temp) / 'module.json').write_text(json.dumps(manifest))
            self.assertEqual(self.execute(Path(temp), cases), wanted)


if __name__ == '__main__':
    unittest.main()
