"""Checks ruled out by operand ranges are not emitted; every other check is.

A range comes from types alone: widened operands, literals, immutable locals,
and a guard that returns outside [A, B]. Traps match the interpreter.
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
export fn widened_at(a: i32, b: i32) -> i32 { return (widened(a, b) % 1000003) as i32 }
export fn scaled_at(a: i32, b: i32) -> i32 { return (scaled(a, b) % 1000003) as i32 }
export fn narrow_at(a: i32, b: i32) -> i32 { return narrow(a, b) }
export fn guarded_at(a: i32, b: i32) -> i32 { return guarded((a as i64) * (b as i64)) }
export fn half_at(a: i32, b: i32) -> i32 { return half((a as i64) * (b as i64)) }
export fn rebound_at(a: i32, b: i32) -> i32 { return rebound((a as i64) * (b as i64)) }
export fn outer_at(a: i32, b: i32) -> i32 { return outer((a as i64) * (b as i64)) }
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
        expected = {'widened': 0, 'scaled': 0, 'guarded': 0}
        kept = ('narrow', 'half', 'rebound', 'outer')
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
