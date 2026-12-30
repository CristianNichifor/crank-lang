"""A proven literal slice index becomes the offset of its load or store."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm import direct_wasm
from crank_lang.backends.direct_wasm import direct_wasm_memory as memory
from crank_lang.backends.direct_wasm.wasm_code import FOLD_LIMIT, decode, fold_offsets
from crank_lang.backends.direct_wasm.wasm_frame import _memarg
from crank_lang.backends.direct_wasm.wasm_tidy import tidy
from crank_lang.backends.shared.wasm_binary import OP, const, local_get, memory_op
from crank_lang.frontend.frontend import Ty
from crank_lang.ir import pass_verify
from tools.checks.conformance import checked

import test_direct_wasm as direct_tests

SIGNED, UNSIGNED = OP["i64.extend_i32_s"], OP["i64.extend_i32_u"]
LOAD = memory_op("i32.load")


def literals(index):
    """The forms index_value() gives a literal index."""
    return const(index, "i64"), const(index, "i32") + SIGNED, const(index, "i32") + UNSIGNED


def emitter(stride, dwarf_slots=None):
    result = object.__new__(memory.MemoryEmitter)
    result.layout = lambda ty: SimpleNamespace(size=stride)
    result.backend = SimpleNamespace(dwarf_slots=dwarf_slots)
    return result


def element(index64, stride, dwarf_slots=None):
    """(code before, code after) for a proven index into a cached slice."""
    target, ty = emitter(stride, dwarf_slots), Ty("slice", Ty("u32"))
    before = target.cached_element((4, 5), ty, index64)
    return before, target.fold_literal_element((4, 5), ty, index64, before)


def program(tail):
    """A loop caches the fields of the slice before tail reads an element."""
    with TemporaryDirectory() as work:
        path = Path(work) / "literal.crk"
        path.write_text(f"""fn ends(items: []u32) -> u32 {{
    mut total: u32 = 0
    for i in 0..items.len {{ total = int.wrapping_add(total, items[i]) }}
    mut low: u32 = 0
    {tail}
    return int.wrapping_add(total, low)
}}

fn main() -> i32 {{
    let items = [3]u32 {{ 5, 7, 9 }}
    return ends(view(items)) as i32
}}
""")
        return checked(path)


def emit(ir, trap_reports=False):
    # Without inlining, the length stays unknown and the guarded read stays.
    backend = direct_wasm.DirectWasmBackend(ir, inline_calls=False)
    backend.trap_reports = trap_reports
    return backend.generate()


def observed(ir):
    """(offsets the emitter folded, memarg offsets of the finished loads)."""
    folded, bodies = [], []
    original = memory.literal_offset

    def offset(index64, stride):
        result = original(index64, stride)
        if result is not None:
            folded.append(result)
        return result

    def record(code, *rest):
        result = tidy(code, *rest)
        bodies.append(result[0])
        return result

    with patch.object(memory, "literal_offset", offset), patch.object(direct_wasm, "tidy", record):
        emit(ir)
    return folded, [_memarg(raw) for body in bodies for op, _, raw in decode(body) if op == 0x28]


PROVEN = "if items.len > 200 { low = items[200] }"


class LiteralElementTests(unittest.TestCase):
    def test_literal_becomes_a_shorter_offset(self):
        for index, stride in ((1, 1), (1, 4), (3, 8), (63, 1), (64, 1), (255, 4), (FOLD_LIMIT - 1, 1)):
            for index64 in literals(index):
                with self.subTest(index=index, stride=stride, index64=index64):
                    before, after = element(index64, stride)
                    self.assertEqual(after, local_get(4) + const(index * stride, "i32") + OP["i32.add"])
                    self.assertLess(len(after), len(before))
                    self.assertEqual(fold_offsets(after + LOAD),
                                     local_get(4) + memory_op("i32.load", offset=index * stride))

    def test_other_indexes_keep_their_code(self):
        cases = [(index64, 4) for index in (0, -1, FOLD_LIMIT // 4, 1 << 30) for index64 in literals(index)]
        cases += [(local_get(3), 4),
                  (local_get(3) + SIGNED, 4),
                  (local_get(3) + const(2, "i64") + OP["i64.add"], 4),
                  (const(1, "i64") + const(2, "i64") + OP["i64.add"], 4),
                  (const(1, "i32") + const(2, "i32") + OP["i32.add"] + SIGNED, 4),
                  (const(2, "i32"), 4),
                  (const(2, "i64"), 0)]
        for index64, stride in cases:
            with self.subTest(index64=index64, stride=stride):
                before, after = element(index64, stride)
                self.assertEqual(after, before)

    def test_dwarf_build_keeps_the_original_form(self):
        before, after = element(const(2, "i64"), 4, dwarf_slots={})
        self.assertEqual(after, before)

    def test_guarded_literal_reaches_the_load(self):
        folded, offsets = observed(program(PROVEN))
        self.assertEqual(set(folded), {800})
        self.assertIn(800, offsets)

    def test_unproven_and_distant_literals_are_not_folded(self):
        for tail in ("low = items[200]",
                     "if items.len > 199 { low = items[200] }",
                     "if items.len > 300 { low = items[300] }"):
            with self.subTest(tail=tail):
                self.assertEqual(observed(program(tail))[0], [])

    def test_module_is_smaller(self):
        ir = program(PROVEN)
        for trap_reports in (False, True):
            with self.subTest(trap_reports=trap_reports):
                after = emit(ir, trap_reports)[0]
                with patch.object(memory, "literal_offset", return_value=None):
                    before = emit(ir, trap_reports)[0]
                self.assertLess(len(after), len(before))

    def test_audit_accepts_the_same_artifact(self):
        ir = program(PROVEN)
        expected = emit(ir, True)
        with pass_verify.verification("direct-wasm"):
            self.assertEqual(emit(ir, True), expected)

    def test_audit_rejects_a_misdirected_fold(self):
        from crank_lang.ir.ir_verify import IRInvariantError
        with pass_verify.verification("direct-wasm"), patch.object(memory, "literal_offset", return_value=804):
            with self.assertRaisesRegex(IRInvariantError, "folded address differs from verified literal"):
                emit(program(PROVEN))

    def test_values_and_traps_match_reference(self):
        runner = direct_tests.DirectWasmTests()
        checker = runner.checked('''
            fn pick(items: []i32) -> i32 {
                mut total = 0
                for i in 0..items.len { total += items[i] }
                if items.len > 2 { total = total * 100 + items[2] }
                return total
            }
            fn replace(items: mut []i32) {
                for i in 0..items.len { items[i] += 1 }
                if items.len > 2 { items[2] = items[2] * 2 }
            }
            fn third(items: []i32) -> i32 {
                mut total = 0
                for i in 0..items.len { total += items[i] }
                return total + items[2]
            }
            export extern "C" fn four_items() -> i32 {
                mut values = [4]i32 { 1, 5, 2, 8 }
                replace(mut values)
                return pick(values)
            }
            export extern "C" fn two_items() -> i32 {
                mut values = [2]i32 { 1, 5 }
                replace(mut values)
                return pick(values)
            }
            export extern "C" fn missing_item() -> i32 {
                let values = [2]i32 { 1, 5 }
                return third(values)
            }
        ''')
        cases = [("four_items", []), ("two_items", []), ("missing_item", [])]
        self.assertEqual(runner.differential(checker, cases),
                         [{"value": "2306"}, {"value": "8"}, {"trap": True}])


if __name__ == "__main__":
    unittest.main()
