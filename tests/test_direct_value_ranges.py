"""Checks ruled out by operand ranges are not emitted; every other check is.

A range comes from types alone: widened operands, literals, immutable locals,
a mask, a guard that returns outside [A, B] and the body of "if x > A". Traps match the interpreter.
"""
from pathlib import Path
import json
import tempfile
import unittest

from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir import lower
from crank_lang.interpreter.runtime import Cell, Interpreter
import test_direct_wasm as scalar
from tools.profiling import wasm_instruction_profile as profile

SOURCE = """
fn widened(a: i32, b: i32) -> i64 { return (a as i64) * (b as i64) + (a as i64) }
fn scaled(a: i32, b: i32) -> i64 { let digit = (b as i64)  return (a as i64) * 10 + digit }
fn narrow(a: i32, b: i32) -> i32 { return a * b + a }
fn guarded(value: i64) -> i32 {
    if value < -2147483648 or value > 2147483647 { return 0 }
    return value as i32
}
fn half(value: i64) -> i32 {
    if value > 2147483647 { return 0 }
    return value as i32
}
fn rebound(value: i64) -> i32 {
    mut copy = value
    if copy < -2147483648 or copy > 2147483647 { return 0 }
    copy = copy * 4
    return copy as i32
}
fn outer(value: i64) -> i32 {
    if value > 0 { if value < -5 or value > 5 { return 0 } }
    return value as i32
}
fn inside(depth: i32) -> i32 {
    if depth > 0 { return depth - 1 }
    return 0
}
fn open_low(value: i32) -> i32 {
    if value < 5 { return value - 10 }
    return 0
}
fn other_arm(value: i32) -> i32 {
    if value > 0 { return 0 } else { return value - 1 }
}
fn rewritten(value: i32) -> i32 {
    mut copy = value
    if copy > 0 {
        copy = copy - 2147483647
        return copy - 2
    }
    return 0
}
fn masked(value: i32) -> u8 { return (255 & value) as u8 }
fn mask_sum(value: i32) -> i32 { return (value & 1023) + 1 }
fn cut(value: i64) -> i16 { return int.truncate(i16, value) }
fn wide_mask(value: i32) -> u8 { return (value & 256) as u8 }
fn negative_mask(value: i32) -> i32 { return (value & -2) + 2 }
export extern "C" fn masked_at(a: i32, b: i32) -> i32 { return masked(a) as i32 }
export extern "C" fn mask_sum_at(a: i32, b: i32) -> i32 { return mask_sum(a) }
export extern "C" fn cut_at(a: i32, b: i32) -> i32 { return cut((a as i64) * (b as i64)) as i32 }
export extern "C" fn wide_mask_at(a: i32, b: i32) -> i32 { return wide_mask(a) as i32 }
export extern "C" fn negative_mask_at(a: i32, b: i32) -> i32 { return negative_mask(a) }
export extern "C" fn inside_at(a: i32, b: i32) -> i32 { return inside(a) + inside(b) }
export extern "C" fn open_low_at(a: i32, b: i32) -> i32 { return open_low(a) }
export extern "C" fn other_arm_at(a: i32, b: i32) -> i32 { return other_arm(a) }
export extern "C" fn rewritten_at(a: i32, b: i32) -> i32 { return rewritten(a) }
export extern "C" fn widened_at(a: i32, b: i32) -> i32 { return (widened(a, b) % 1000003) as i32 }
export extern "C" fn scaled_at(a: i32, b: i32) -> i32 { return (scaled(a, b) % 1000003) as i32 }
export extern "C" fn narrow_at(a: i32, b: i32) -> i32 { return narrow(a, b) }
export extern "C" fn guarded_at(a: i32, b: i32) -> i32 { return guarded((a as i64) * (b as i64)) }
export extern "C" fn half_at(a: i32, b: i32) -> i32 { return half((a as i64) * (b as i64)) }
export extern "C" fn rebound_at(a: i32, b: i32) -> i32 { return rebound((a as i64) * (b as i64)) }
export extern "C" fn outer_at(a: i32, b: i32) -> i32 { return outer((a as i64) * (b as i64)) }
"""
VALUES = (-2147483648, -65536, -3, -1, 0, 1, 2, 46341, 65536, 2147483647)


class ValueRangeTests(unittest.TestCase):
    execute = scalar.DirectWasmTests.execute

    @classmethod
    def setUpClass(cls):
        cls.ir = lower(scalar.DirectWasmTests.checked(cls(), SOURCE))

    def test_only_proven_checks_are_dropped(self):
        backend = DirectWasmBackend(self.ir, inline_calls=False)
        binary, _ = backend.generate()
        _, blocks, _ = profile.instrument(binary, getattr(backend, 'stack_global', 0))
        # narrow can overflow i32; half's guard leaves the lower bound open;
        # rebound and outer cast a value their guard does not bound.
        # inside subtracts under "depth > 0"; open_low has no lower bound,
        # other_arm subtracts in the else arm and rewritten writes its local.
        # A mask that is not negative bounds its result; int.truncate never fails.
        expected = {'widened': 0, 'scaled': 0, 'guarded': 0, 'inside': 0, 'masked': 0, 'mask_sum': 0, 'cut': 0}
        kept = ('narrow', 'half', 'rebound', 'outer', 'open_low', 'other_arm', 'rewritten', 'wide_mask', 'negative_mask')
        found = {name: sum(block['classes']['trap_guard'] for block in blocks
                           if block['function'] == backend.functions[name]) for name in (*expected, *kept)}
        self.assertEqual({name: found[name] for name in expected}, expected)
        for name in kept:
            self.assertGreater(found[name], 0, name)

    def test_traps_match_the_interpreter(self):
        vectors = [(name, [a, b]) for name in self.ir.exports for a in VALUES for b in VALUES]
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
