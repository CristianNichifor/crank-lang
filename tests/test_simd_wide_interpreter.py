"""Portable vector execution and layout without a target compiler."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Node, Ty
from crank_lang.frontend.modules import compile_path
from crank_lang.interpreter.runtime import Interpreter
from crank_lang.ir.ir import lower
from test_simd_operations import IMPORT, INTEGERS, float_test, shape_test


class WideInterpreterTests(unittest.TestCase):
    def checked(self, source):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "main.crk"
            path.write_text(IMPORT + source, encoding="utf-8")
            _, checker, diagnostics, _ = compile_path(path)
            self.assertEqual(diagnostics, [])
            return lower(checker)

    def test_both_widths_match_scalar_oracle(self):
        cases = []
        for width in (128, 256):
            for ty, _, bits, signed in INTEGERS:
                cases.append(shape_test(ty, width // bits, bits, signed))
            cases.extend((shape_test("f32", width // 32), shape_test("f64", width // 64),
                          float_test("f32", width // 32, 2147483648, 2143289345, 2139095041),
                          float_test("f64", width // 64, 9223372036854775808, 9221120237041090561, 9218868437227405313)))
        source = "\n".join(case.replace('test "', f'test "{i} ', 1) for i, case in enumerate(cases))
        ir = self.checked(source)
        self.assertEqual(len(ir.tests), len(cases))
        vm = Interpreter(ir)
        for test in ir.tests:
            with self.subTest(case=test.value):
                vm.test(test)

    def test_generic_upper_lane_and_mixed_layout(self):
        ir = self.checked("""
type Packet { tag: u8, short: simd.Vector(u8, 16), wide: [2]simd.Vector(u8, 32), end: u8 }
fn last(comptime T: Type, comptime N: usize, v: simd.Vector(T, N)) -> T {
    return simd.extract(v, N - 1)
}
fn probe() -> u8 {
    let v = simd.replace(simd.splat(u8, 32, 0), 31, 99)
    return last(v)
}
""")
        vm = Interpreter(ir)
        self.assertEqual(vm.run("probe"), 99)
        for target in ("native64", "wasm32"):
            packet = vm.layouts.layout(Ty("Packet"), target)
            self.assertEqual((packet.size, packet.alignment), (112, 16))
            self.assertEqual([field.offset for field in packet.fields], [0, 16, 32, 96])

    def test_first_operand_is_copied_before_second_runs(self):
        vm = Interpreter(self.checked("fn main() {}"))
        left = {"lanes": [255] * 32}
        def evaluate(child):
            if child is first:
                return left
            left["lanes"][31] = 3
            return {"lanes": [1] * 32}

        first, second = Node("name", None, "a"), Node("name", None, "b")
        node = Node("simd", None, "wrapping_add", [first, second],
                    {"simd_shape": Ty("@simd.Vector", Ty("u8"), 32)})
        with patch.object(vm, "expr", side_effect=evaluate) as calls, \
                patch.object(vm, "numeric_intrinsic", side_effect=AssertionError("per-lane dispatch")):
            self.assertEqual(vm.simd(node)["lanes"], [0] * 32)
        self.assertEqual(calls.call_count, 2)
        self.assertEqual(left["lanes"][31], 3)
