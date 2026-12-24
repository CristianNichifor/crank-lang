"""A descending index below the length drops its store check; others keep it.

`mut i = s.len` gives i <= s.len, and a checked `i -= c` only lowers i, so the
bound holds on every iteration; `while i > L` gives i >= L + 1. Together they
prove `s[i - 1]`. Traps for out-of-range starts match the interpreter.
"""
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
fn down(out: mut []u8, floor: usize) {
    mut i = out.len
    while i > floor { out[i - 1] = 7  i -= 1 }
}
fn pairs(out: mut []u8, floor: usize) {
    mut i = out.len
    while i > floor { out[i - 1] = 1  i -= 1 }
    i = out.len
    while i >= 2 { out[i - 1] = 2  out[i - 2] = 3  i -= 2 }
}
fn below(out: mut []u8, floor: usize) {
    mut i = out.len
    while i > floor { out[i - 2] = 7  i -= 1 }
}
fn at_length(out: mut []u8, floor: usize) {
    mut i = out.len
    while i > floor { out[i] = 7  i -= 1 }
}
fn rewound(out: mut []u8, floor: usize) {
    mut i = out.len
    mut raised = false
    while i > floor { out[i - 1] = 7  i -= 1  if !raised { raised = true  i += 2 } }
}
fn digits(out: mut []u8, at: usize, count: usize) -> i32 {
    if at > out.len or count > out.len - at { return -1 }
    mut end = at + count
    while end > at { out[end - 1] = 9  end -= 1 }
    return 0
}
fn loose(out: mut []u8, at: usize, count: usize) -> i32 {
    if at > out.len or count > out.len - at + 1 { return -1 }
    mut end = at + count
    while end > at { out[end - 1] = 9  end -= 1 }
    return 0
}
fn last(out: mut []u8, at: usize, count: usize) -> i32 {
    if at > out.len or count > out.len - at { return -1 }
    mut end = at + count
    while end > at + 1 { out[end - 1] = 9  out[end - 2] = 9  end -= 2 }
    if end > at { out[end - 1] = 9 } else { out[end] = 8 }
    return 0
}
fn last_unguarded(out: mut []u8, at: usize, count: usize) -> i32 {
    if at > out.len or count > out.len - at { return -1 }
    mut end = at + count
    while end > at + 1 { out[end - 1] = 9  out[end - 2] = 9  end -= 2 }
    if count > 0 { out[end - 1] = 9 } else { out[end] = 8 }
    return 0
}
fn sum(out: []u8) -> i32 {
    mut total = 0
    mut i: usize = 0
    while i < out.len { total = total * 10 + (out[i] as i32)  i += 1 }
    return total
}
export extern "C" fn down_at(floor: i32) -> i32 { mut data = [4]u8 {1, 1, 1, 1}  down(mut data, floor as usize)  return sum(data) }
export extern "C" fn pairs_at(floor: i32) -> i32 { mut data = [5]u8 {1, 1, 1, 1, 1}  pairs(mut data, floor as usize)  return sum(data) }
export extern "C" fn below_at(floor: i32) -> i32 { mut data = [4]u8 {1, 1, 1, 1}  below(mut data, floor as usize)  return sum(data) }
export extern "C" fn at_length_at(floor: i32) -> i32 { mut data = [4]u8 {1, 1, 1, 1}  at_length(mut data, floor as usize)  return sum(data) }
export extern "C" fn rewound_at(floor: i32) -> i32 { mut data = [4]u8 {1, 1, 1, 1}  rewound(mut data, floor as usize)  return sum(data) }
export extern "C" fn digits_at(at: i32, count: i32) -> i32 { mut data = [4]u8 {1, 1, 1, 1}  let status = digits(mut data, at as usize, count as usize)  return status * 100000 + sum(data) }
export extern "C" fn last_at(at: i32, count: i32) -> i32 { mut data = [4]u8 {1, 1, 1, 1}  let status = last(mut data, at as usize, count as usize)  return status * 100000 + sum(data) }
export extern "C" fn last_unguarded_at(at: i32, count: i32) -> i32 { mut data = [4]u8 {1, 1, 1, 1}  let status = last_unguarded(mut data, at as usize, count as usize)  return status * 100000 + sum(data) }
export extern "C" fn loose_at(at: i32, count: i32) -> i32 { mut data = [4]u8 {1, 1, 1, 1}  let status = loose(mut data, at as usize, count as usize)  return status * 100000 + sum(data) }
"""
I32 = (-1, 0, 1, 2, 3, 4, 5)
PAIRS = [(at, count) for at in (0, 1, 3, 4, 5) for count in (0, 1, 2, 3, 4, 5)]


class DescendingIndexTests(unittest.TestCase):
    execute = scalar.DirectWasmTests.execute

    @classmethod
    def setUpClass(cls):
        cls.ir = lower(scalar.DirectWasmTests.checked(cls(), SOURCE))

    def guards(self):
        backend = DirectWasmBackend(self.ir, inline_calls=False)
        # Count what the typed proofs leave, before Wasm intervals drop more.
        with mock.patch.object(direct_wasm, 'drop_decided_checks', lambda code, arity: code):
            binary, _ = backend.generate()
        _, blocks, _ = profile.instrument(binary, backend.stack_global)
        return {name: sum(block['classes']['trap_guard'] for block in blocks
                          if block['function'] == backend.functions[name])
                for name in ('down', 'pairs', 'below', 'at_length', 'rewound', 'digits', 'loose', 'last',
                             'last_unguarded')}

    def test_proven_descending_stores_lose_their_checks(self):
        guards = self.guards()
        # down keeps only the checked `i -= 1`; `s[i - 2]` under i >= 1 and
        # `s[i]` under i <= len keep the subtraction and bounds checks, and a
        # loop that also raises i loses the bound.
        self.assertEqual(guards['down'], 1)
        self.assertEqual(guards['pairs'], 2)
        self.assertEqual(guards['below'], guards['down'] + 2)
        self.assertEqual(guards['at_length'], guards['down'] + 1)
        self.assertGreaterEqual(guards['rewound'], guards['down'] + 2)
        # A guard `count <= len - at` bounds `end = at + count`; one that
        # allows one more byte does not, and adds its own addition check.
        self.assertEqual(guards['loose'], guards['digits'] + 3)
        # "if end > at" proves the then-branch store; "if count > 0" does not
        # bound end itself, and neither condition proves the else-branch store.
        self.assertLess(guards['last'], guards['last_unguarded'])

    def test_out_of_range_stores_trap_like_the_interpreter(self):
        names = ('down_at', 'pairs_at', 'below_at', 'at_length_at', 'rewound_at')
        vm, cases, wanted = Interpreter(self.ir, limit=100000), [], []
        for name in names:
            for floor in I32:
                fn = self.ir.functions[self.ir.exports[name]]
                try:
                    value = vm.invoke(fn, {p.value: Cell(arg) for p, arg in zip(fn.attrs['params'], [floor], strict=True)})
                    wanted.append({'value': str(value)})
                except Fault:
                    wanted.append({'trap': True})
                cases.append((name, [str(floor)]))
        for name in ('digits_at', 'loose_at', 'last_at', 'last_unguarded_at'):
            for args in PAIRS:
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