"""Index checks dominated by `i < s.len` on a stable view are elided.

Every other index keeps its check; traps match the interpreter.
"""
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
fn space(byte: u8) -> bool { return byte == 32 }
fn skip(data: []u8, pos: mut usize) { while pos < data.len and space(data[pos]) { pos += 1 } }
fn total(data: []u8) -> u32 {
    mut sum: u32 = 0
    mut i: usize = 0
    while i < data.len { sum += data[i] as u32  i += 1 }
    return sum
}
fn late(data: []u8, start: usize) -> u8 {
    mut last: u8 = 0
    mut i = start
    while i < data.len { i += 1  last = data[i] }
    return last
}
fn reversed(data: []u8, start: usize) -> u8 {
    mut i = start
    if data[i] == 0 and i < data.len { return 1 }
    return 0
}
fn bump(pos: mut usize) { pos += 2 }
fn moved(data: []u8, start: usize) -> u8 {
    mut i = start
    mut last: u8 = 0
    while i < data.len { bump(mut i)  last = data[i] }
    return last
}
fn header(data: []u8, start: usize) -> u32 {
    mut i = start
    mut sum: u32 = 0
    while i < data.len {
        let remaining = data.len - i
        if remaining < 3 { return sum }
        sum += (data[i + 1] as u32) + (data[i + 2] as u32)
        i += 3
    }
    return sum
}
fn ahead(data: []u8, start: usize) -> u32 {
    mut i = start
    mut sum: u32 = 0
    while i + 1 < data.len { sum += data[i + 1] as u32  i += 2 }
    return sum
}
fn beyond(data: []u8, start: usize) -> u32 {
    mut i = start
    mut sum: u32 = 0
    while data.len - i > 1 { sum += data[i + 2] as u32  i += 2 }
    return sum
}
export fn header_at(start: i32) -> i32 { let data = [7]u8 {1, 2, 3, 4, 5, 6, 7}  return header(data, start as usize) as i32 }
export fn ahead_at(start: i32) -> i32 { let data = [3]u8 {1, 2, 3}  return ahead(data, start as usize) as i32 }
export fn beyond_at(start: i32) -> i32 { let data = [3]u8 {1, 2, 3}  return beyond(data, start as usize) as i32 }
export fn skip_at(start: i32) -> i32 { let data = [4]u8 {32, 32, 7, 32}  mut pos = start as usize  skip(data, mut pos)  return pos as i32 }
export fn total_at() -> i32 { let data = [4]u8 {1, 2, 3, 4}  return total(data) as i32 }
export fn late_at(start: i32) -> i32 { let data = [3]u8 {1, 2, 3}  return late(data, start as usize) as i32 }
export fn reversed_at(start: i32) -> i32 { let data = [3]u8 {0, 2, 3}  return reversed(data, start as usize) as i32 }
export fn moved_at(start: i32) -> i32 { let data = [5]u8 {1, 2, 3, 4, 5}  return moved(data, start as usize) as i32 }
"""
STARTS = (0, 1, 2, 3, 4, 5, 8)


class CountedLoopTests(unittest.TestCase):
    execute = scalar.DirectWasmTests.execute

    @classmethod
    def setUpClass(cls):
        cls.ir = lower(scalar.DirectWasmTests.checked(cls(), SOURCE))

    def test_only_dominated_indexes_lose_their_guard(self):
        # Inlining would fold these functions into their callers.
        backend = DirectWasmBackend(self.ir, inline_calls=False)
        binary, _ = backend.generate()
        _, blocks, _ = profile.instrument(binary, backend.stack_global)
        expected = {'skip': 1, 'total': 2, 'late': 2, 'reversed': 1, 'moved': 1, 'header': 3, 'ahead': 3, 'beyond': 5}
        found = {name: sum(block['classes']['trap_guard'] for block in blocks
                           if block['function'] == backend.functions[name]) for name in expected}
        # skip keeps only its addition check, total only its two additions;
        # late, reversed and moved keep their index check. header keeps its
        # subtraction and two additions (two widened bytes cannot overflow u32), ahead its three additions; beyond
        # (one index past its proof) keeps the index addition and bound.
        self.assertEqual(found, expected)

    def test_traps_match_the_interpreter(self):
        vectors = [(name, [start]) for name in ('skip_at', 'late_at', 'reversed_at', 'moved_at',
                                                       'header_at', 'ahead_at', 'beyond_at') for start in STARTS]
        vectors.append(('total_at', []))
        vm, cases, wanted = Interpreter(self.ir, limit=100000), [], []
        for name, args in vectors:
            fn = self.ir.functions[self.ir.exports[name]]
            try:
                value = vm.invoke(fn, {p.value: Cell(arg) for p, arg in zip(fn.attrs['params'], args, strict=True)})
                wanted.append({'value': str(value)})
            except Fault:
                wanted.append({'trap': True})
            cases.append((name, [str(arg) for arg in args]))
        self.assertTrue(any('trap' in item for item in wanted))
        with tempfile.TemporaryDirectory() as temp:
            binary, manifest = DirectWasmBackend(self.ir).generate()
            (Path(temp) / 'module.wasm').write_bytes(binary)
            (Path(temp) / 'module.json').write_text(json.dumps(manifest))
            self.assertEqual(self.execute(Path(temp), cases), wanted)


if __name__ == '__main__':
    unittest.main()
