"""Scalar bindings in modules that also need addressable storage."""
import math
import struct
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm.direct_wasm_memory import MemoryEmitter, load, store
from crank_lang.frontend.frontend import Fault, Ty
from crank_lang.ir.ir import lower
from crank_lang.interpreter.runtime import Cell, Interpreter
import test_direct_wasm as scalar


class ScalarLocalTests(unittest.TestCase):
    checked = scalar.DirectWasmTests.checked
    generate = scalar.DirectWasmTests.generate
    execute = scalar.DirectWasmTests.execute
    direct = scalar.DirectWasmTests.direct
    differential = scalar.DirectWasmTests.differential

    def test_binding_identity_and_unwind(self):
        checker = self.checked("""
            error Error { Expected = "expected" }
            context Log { digit: mut i32 }
            type Box { value: i32 }
            fn push(trace: mut i32, digit: i32) { trace = trace * 10 + digit }
            fn bump(x: mut i32) -> i32 { x = 89 return 2 }
            fn fail_if(flag: bool) -> Error!i32 { if flag { fail Error.Expected } return 3 }
            fn walk(trace: mut i32, flag: bool) -> Error!i32 using Log {
                mut x = context.digit
                defer push(mut trace, x)
                if x > 0 {
                    mut x = x + 1
                    defer push(mut trace, x)
                    let b = Box {value: bump(mut x)}
                    x = b.value + 3
                }
                x += 2
                let v = try fail_if(flag)
                return x + v
            }
            fn reset(x: mut i32) { x = 89 }
            fn captured(x: mut i32) -> i32 { defer reset(mut x) return x }
            export extern "C" fn result(flag: bool) -> i32 {
                mut trace = 0
                with Log = Log {digit: 2} {
                    let result = walk(mut trace, flag) catch 9
                    return trace * 10 + result
                }
            }
            export extern "C" fn aliases() -> i32 {
                mut x = 7
                x += bump(mut x)
                let y = captured(mut x)
                return y * 100 + x
            }
            export extern "C" fn loops() -> i32 {
                mut values = [4]i32 {1,2,3,4}
                mut trace = 0
                mut value = 8
                for value in values {
                    defer push(mut trace, value)
                    if value == 1 { continue }
                    if value == 3 { break }
                }
                for mut value in values {
                    if value == 2 { value += bump(mut value) } else { value += 1 }
                }
                assert(values == [4]i32 {2,4,4,5})
                return trace * 10 + value
            }
        """)
        vm = Interpreter(lower(checker))
        cases = [('result', ['0']), ('result', ['1']), ('aliases', []), ('loops', [])]
        for (name, args), expected in zip(cases, [547, 549, 989, 1238]):
            fn = vm.checker.functions[name]
            bindings = {p.value: Cell(bool(int(arg))) for p, arg in zip(fn.attrs['params'], args)}
            self.assertEqual(vm.invoke(fn, bindings), expected)
        self.assertEqual(self.differential(checker, cases * 2),
                         [{'value': str(v)} for v in [547, 549, 989, 1238] * 2])

    def test_hidden_context_precedes_same_named_scalar_parameter(self):
        checker = self.checked("""
            context C { val: mut i32 }
            fn pick(c: C) -> i32 { return c.val }
            fn a(context: i32) -> i32 using C { return pick(context) }
            fn b(context: i64) -> i32 using C { context.val += 6 return pick(context) }
            export extern "C" fn probe() -> i32 {
                with C = C {val: 17} { return a(0) * 100 + b(4) }
            }
        """)
        self.assertEqual(Interpreter(lower(checker)).run('probe'), 1723)
        self.assertEqual(self.differential(checker, [('probe', [])]), [{'value': '1723'}])

    def test_narrow_parameters_float_bits_and_checked_trap(self):
        checker = self.checked("""
            fn force_memory(x: mut i32) { x = 0 }
            export extern "C" fn narrow(x: u8, add: bool) -> u8 {
                mut y = x
                if add { y += 1 }
                return y
            }
            export extern "C" fn rounded(x: f32, add: bool) -> f32 {
                mut y = x
                if add { y += 1.0 }
                return y
            }
        """)
        vm = Interpreter(lower(checker))
        def narrow(value, add):
            return vm.invoke(vm.checker.functions['narrow'], {'x': Cell(value), 'add': Cell(add)})
        self.assertEqual(narrow(0, True), 1)
        self.assertEqual(narrow(255, False), 255)
        with self.assertRaises(Fault):
            narrow(255, True)
        def rounded(value, add):
            return vm.invoke(vm.checker.functions['rounded'], {'x': Cell(value), 'add': Cell(add)})
        self.assertEqual(math.copysign(1, rounded(-0.0, False)), -1)
        self.assertEqual(rounded(16777216.0, True), 16777216.0)
        cases = [('narrow', ['0', '1']), ('narrow', ['255', '0']), ('narrow', ['255', '1']),
                 ('rounded', ['-0', '0']), ('rounded', ['16777216', '1']), ('narrow', ['0', '0'])]
        self.assertEqual(self.differential(checker, cases), [
            {'value': '1'}, {'value': '255'}, {'trap': True}, {'value': '80000000'},
            {'value': struct.pack('>f', 16777216).hex()}, {'value': '0'}])

    def test_scalar_values_do_not_reserve_frame_slots(self):
        checker = self.checked("""
            fn set(x: mut f64) { x = 12.0 }
            export extern "C" fn promoted(x: f64) -> f64 { mut y = x y += x return y }
            export extern "C" fn addressed(x: f64) -> f64 { mut y = x set(mut y) return y }
        """)
        generate = MemoryEmitter.generate
        bodies = {}
        def record(emitter):
            code = generate(emitter)
            bodies[emitter.fn.value] = emitter.frame_size, code
            return code
        with patch.object(MemoryEmitter, 'generate', record):
            self.generate(checker)
        self.assertEqual(bodies['promoted'][0], 0)
        self.assertGreaterEqual(bodies['addressed'][0], 8)
        for instruction in (load(Ty("f64")), store(Ty("f64"))):
            self.assertNotIn(instruction, bodies['promoted'][1])
            self.assertIn(instruction, bodies['addressed'][1])
