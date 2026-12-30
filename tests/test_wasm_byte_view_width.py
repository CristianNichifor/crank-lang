"""Reusing a byte comparison's width must preserve evaluation and range traps."""
import shutil
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.direct_wasm.direct_wasm_memory import MemoryEmitter
from crank_lang.backends.direct_wasm.wasm_code import decode
from crank_lang.backends.shared.wasm_binary import OP
from crank_lang.frontend.frontend import compile_source
from crank_lang.ir import pass_verify
import test_wasm_binary as wasm_binary_tests


def original(emitter, node, base, ty):
    return emitter.range_end(node, base, ty), None


def module(end="int.wrapping_add(start, width)", *, reverse=False):
    view = f"data[start..{end}]"
    comparison = f"key == {view}" if reverse else f"{view} == key"
    source = f"""
fn same(data: []u8, start: usize, width: usize, key: []u8) -> bool {{
    return {comparison}
}}
export extern "C" fn entry(at: usize, count: usize) -> bool {{
    return same("abcd", at, count, "bc")
}}
"""
    return emit(source)


def emit(source):
    _, _, checker, diagnostics = compile_source(source)
    if diagnostics:
        raise AssertionError(diagnostics)
    with pass_verify.verification("direct-wasm"):
        backend = DirectWasmBackend(checker)
        backend.generate()
    return backend.module


class ByteViewWidth(unittest.TestCase):
    def test_removes_subtraction_preserving_range_checks_on_either_side(self):
        view = MemoryEmitter.byte_view
        samples = []

        def observe(emitter, node):
            result = view(emitter, node)
            if node.kind == "slice":
                samples.append([raw for _, _, raw in decode(result[0])])
            return result

        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                with patch.object(MemoryEmitter, "byte_view", observe):
                    with patch.object(MemoryEmitter, "byte_view_end", original):
                        before = module(reverse=reverse)
                    after = module(reverse=reverse)
                old, new = samples
                samples.clear()
                self.assertEqual(len(old) - len(new), 3)
                self.assertIn(OP["i64.sub"], old)
                self.assertNotIn(OP["i64.sub"], new)
                for guard in ("i64.lt_u", "i64.gt_u"):
                    self.assertIn(OP[guard], new)
                self.assertLess(len(after.encode()), len(before.encode()))

    def test_unrelated_starts_and_other_operations_are_unchanged(self):
        for end in ("int.wrapping_add(width, start)", "int.wrapping_sub(start, width)", "start + width", "width"):
            with self.subTest(end=end):
                with patch.object(MemoryEmitter, "byte_view_end", original):
                    before = module(end)
                self.assertEqual(module(end).encode(), before.encode())

    @unittest.skipUnless(shutil.which("node"), "Node.js is required")
    def test_exact_end_empty_past_end_and_wrap(self):
        for reverse in (False, True):
            wasm_binary_tests.EngineTests().run_module(module(reverse=reverse), """
assert.equal(e.entry(1n, 2n), 1);
assert.equal(e.entry(2n, 2n), 0);
assert.equal(e.entry(4n, 0n), 0);
assert.throws(() => e.entry(2n, 3n), WebAssembly.RuntimeError);
assert.throws(() => e.entry(2n, -1n), WebAssembly.RuntimeError);
""")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required")
    def test_width_evaluated_once(self):
        emitted = emit("""
fn advance(n: mut usize) -> usize { n += 1 return n }
export extern "C" fn entry(start: usize) -> usize {
    mut n: usize = 1
    let data: []u8 = "abcd"
    if data[start..int.wrapping_add(start, advance(mut n))] == "bc" { return n }
    return 0
}
""")
        wasm_binary_tests.EngineTests().run_module(emitted, "assert.equal(e.entry(1n), 2n);")
