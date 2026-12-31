"""Direct counts retain the exact contracts of all bundled helpers."""
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.c.simd_count import emit_count
from crank_lang.frontend.modules import compile_path
from crank_lang.interpreter.runtime import Interpreter
from crank_lang.ir.ir import lower


SOURCE = '''import "base:simd"
import "core:simd_mask"

fn change(value: mut simd.Vector(u8, 32)) -> simd.Vector(u8, 32) {
    value = simd.replace(value, 31, 1)
    return value
}

export extern "C" fn verify() -> usize {
    mut v = simd.splat(u8, 32, 0)
    return simd_mask.count(simd_mask.equal(v, change(mut v)))
}
'''
DIRECT = "__builtin_reduce_add((("


def program(source=SOURCE):
    with tempfile.TemporaryDirectory() as work:
        path = Path(work) / "main.crk"
        path.write_text(source)
        _, checker, diagnostics, _ = compile_path(path)
        if diagnostics:
            raise AssertionError(diagnostics)
        return lower(checker)


def emit(ir, enabled=True):
    backend = CBackend(ir, profile="freestanding", experimental_simd_int=enabled)
    backend._native_simd = enabled
    code, _ = backend.generate()
    return code, backend.function_symbols


def helper(ir, name):
    return next(f for key, f in ir.functions.items() if re.fullmatch(rf"m[0-9]+__{name}(?:__ct_[0-9]+)?", key))


class DirectCountTests(unittest.TestCase):
    def test_once_left_to_right_snapshot_and_scalar_fallback(self):
        ir = program()
        self.assertEqual(Interpreter(ir).run("verify"), 31)
        code, symbols = emit(ir)
        self.assertEqual(code.count(DIRECT), 1)
        self.assertNotIn(DIRECT, emit(ir, False)[0])
        before, after = code.split("#ifdef UNI_USE_BYTE_COUNT")
        # A by-value snapshot of the first argument precedes the only mutation.
        call = re.escape(symbols["change"])
        mutation, = re.finditer(rf"(\w+) = {call}\(&?(\w+)\);", before)
        address, = re.findall(rf"\*{mutation[2]} = &\((\w+)\);", before[:mutation.start()])
        snapshot, = re.findall(rf"(\w+) = {address};", before[:mutation.start()])
        packed, fallback = after.split("#else", 1)
        self.assertIn(f"&{snapshot}.f_lanes", packed)
        self.assertIn(f"&{mutation[1]}.f_lanes", packed)
        self.assertEqual(packed.count(" & 1)"), 2)
        eq, count = [symbols[helper(ir, n).value] for n in ("equal", "count")]
        self.assertIn(f"{count}({eq}({snapshot}, {mutation[1]}))", fallback)

    def test_mutable_operands_of_other_mask_producers_are_not_vector_values(self):
        for params, args in (("v: mut usize, n: usize", "mut v, 3"),
                             ("n: usize, v: mut usize", "3, mut v")):
            with self.subTest(params=params):
                ir = program(f'''import "base:simd"
import "core:simd_mask"

type M = simd_mask.Mask(simd.Vector(u8, 32))

fn value({params}) -> M {{
    v += n
    return M {{ bits: 7 }}
}}

export extern "C" fn verify() -> usize {{
    mut v: usize = 0
    return simd_mask.count(value({args}))
}}
''')
                self.assertEqual(Interpreter(ir).run("verify"), 3)
                code, symbols = emit(ir)
                self.assertNotIn(DIRECT, code)
                self.assertIn(f" = {symbols['value']}(", code)

    def test_missing_types_and_mismatched_callees_decline_fusion(self):
        ir = program()
        backend = CBackend(ir, profile="freestanding", experimental_simd_int=True)
        outer = ir.functions["verify"].children[-1].children[0]
        inner = outer.children[1]
        for node in (outer, inner, *inner.children[1:]):
            resolved = node.attrs.pop("resolved")
            self.assertIsNone(emit_count(backend, outer))
            node.attrs["resolved"] = resolved
        for node in (outer, inner):
            callee = node.attrs.pop("callee")
            self.assertIsNone(emit_count(backend, outer))
            node.attrs["callee"] = callee

    def test_modified_bundled_helpers_decline_fusion(self):
        for name in ("equal", "flag", "make", "count", "bitmask", "active_bits"):
            with self.subTest(helper=name):
                ir = program()
                helper(ir, name).children.append(helper(ir, name).children[-1])
                code, _ = emit(ir)
                self.assertNotIn(DIRECT, code)
                if name in ("equal", "flag", "make"):
                    self.assertNotIn("__builtin_ia32_pmovmskb128", code)

    def test_changed_equality_operator_and_shift_are_observable(self):
        ir = program()
        loop = helper(ir, "equal").children[3].attrs["body"][1]
        comparison = loop.attrs["body"][0].children[0]
        self.assertEqual(comparison.value, "==")
        comparison.value = "!="
        code, _ = emit(ir)
        self.assertNotIn(DIRECT, code)
        self.assertNotIn("__builtin_ia32_pmovmskb128", code)

        ir = program()
        shift = helper(ir, "active_bits").children[0].children[0]
        self.assertEqual(shift.value, ">>")
        shift.value = "<<"
        code, _ = emit(ir)
        self.assertNotIn(DIRECT, code)
        self.assertIn("__builtin_ia32_pmovmskb128", code)

    def test_original_mask_operations_and_non_byte_lanes_stay_unfused(self):
        for source in (SOURCE.replace("u8, 32", "u16, 16").replace(", 31,", ", 15,"),
                       SOURCE.replace("simd_mask.equal", "simd_mask.less"),
                       SOURCE.replace("return simd_mask.count(simd_mask.equal(v, change(mut v)))",
                                      "let hits = simd_mask.equal(v, change(mut v))\n    return simd_mask.count(hits)")):
            with self.subTest(source=source):
                self.assertNotIn(DIRECT, emit(program(source))[0])

    @unittest.skipUnless(shutil.which("clang"), "Clang unavailable")
    def test_cross_target_syntax_and_fallback(self):
        code, _ = emit(program())
        for target in ("x86_64-linux-gnu", "aarch64-linux-gnu", "wasm32"):
            with self.subTest(target=target):
                clang = ["clang", "--target=" + target, "-ffreestanding", "-std=c11", "-x", "c", "-"]
                source = subprocess.check_output([*clang, "-E", "-P"], text=True, input=code, timeout=30)
                self.assertEqual(DIRECT in source, target != "wasm32")
                subprocess.run([*clang, "-fsyntax-only", "-Werror"], text=True, input=code, check=True, timeout=30)
