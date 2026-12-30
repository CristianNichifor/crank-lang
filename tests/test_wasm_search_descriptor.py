"""A search and subsequent byte views share the stable parameter descriptor."""
import shutil
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm import direct_wasm_memory as memory
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.direct_wasm.wasm_code import decode
from crank_lang.backends.shared.wasm_binary import Module, OP, memory_op
from crank_lang.frontend.frontend import compile_source
from crank_lang.ir import pass_verify
from crank_lang.ir.ir_verify import IRInvariantError
import test_wasm_binary


SPLIT = """
import "core:bytes"
import "core:option"

export extern "C" fn entry(separator: u8) -> usize {
    let rows = bytes.split("abc|a/b|c/d|e", '|')
    mut total: usize = 0
    for row in rows {
        match bytes.split_once(row, separator) {
            option.Option.Some(parts) { total += parts.right.len }
            option.Option.None { total += 1 }
        }
    }
    return total
}
"""
RANGE = """
fn scan(data: []u8, from: usize, stop: usize) -> usize {
    let at = bytes_find(data, '/', from)
    return data[at..stop].len
}
export extern "C" fn entry(from: usize, stop: usize) -> usize {
    return scan("abc/de/fghijk", from, stop)
}
"""


def emit(source):
    _, _, checker, diagnostics = compile_source(source)
    if diagnostics:
        raise AssertionError(diagnostics)
    with pass_verify.verification("direct-wasm"):
        backend = DirectWasmBackend(checker)
        backend.generate()
    return backend.module


class SearchDescriptor(unittest.TestCase):
    def test_split_reuses_snapshot_across_both_views(self):
        chunks = []
        define = Module.define_function

        def record(module, index, slots, code, *args, **kwargs):
            chunks.append([raw for _, _, raw in decode(code)])
            return define(module, index, slots, code, *args, **kwargs)

        def descriptor_loads():
            chunks.clear()
            with patch.object(Module, "define_function", record):
                binary = emit(SPLIT).encode()
            # Count declared descriptor field loads in the search helpers.
            # The search word itself is an i64.load at offset zero.
            loads = sum(body.count(memory_op("i32.load")) + body.count(memory_op("i64.load", offset=8))
                        for body in chunks if OP["i64.ctz"] in body)
            return len(binary), loads

        with patch.object(memory, "searched_slices", return_value=()):
            size, loads = descriptor_loads()
        actual, kept = descriptor_loads()
        self.assertLess(actual, size)
        self.assertGreaterEqual(loads - kept, 4)

    def test_unrelated_or_mutable_inputs_do_not_share_fields(self):
        separate = RANGE.replace("data: []u8", "data: []u8, other: []u8").replace(
            "data[at..stop]", "other[at..stop]").replace('scan("abc', 'scan("more", "abc')
        mutable = RANGE.replace("data: []u8", "data: mut []u8").replace(
            'return scan("abc/de/fghijk", from, stop)', 'mut a = [8]u8 { repeat 47 } return scan(mut a, from, stop)')
        for source in (separate, mutable, RANGE.replace("data[at..stop].len", "at + stop")):
            with self.subTest(source=source):
                with patch.object(memory, "searched_slices", return_value=()):
                    baseline = emit(source).encode()
                self.assertEqual(emit(source).encode(), baseline)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required")
    def test_implicit_end_and_side_effecting_start(self):
        source = """
fn advance(index: mut usize) -> usize {
    let old = index
    index += 1
    return old
}
fn tail(data: []u8) -> usize {
    mut at = bytes_find(data, '/', 0)
    let rest = data[advance(mut at)..]
    return rest.len * 100 + at
}
export extern "C" fn entry() -> usize { return tail("abc/de/fghijk") }
"""
        test_wasm_binary.EngineTests().run_module(emit(source), "assert.equal(e.entry(), 1004n);")

    def test_bad_cache_is_detected(self):
        with patch.object(memory.MemoryEmitter, "cached_slice", return_value=(999, 998)), \
                self.assertRaisesRegex(IRInvariantError, "another descriptor"):
            emit(RANGE)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required")
    def test_scalar_and_word_search_still_check_both_range_ends(self):
        test_wasm_binary.EngineTests().run_module(emit(RANGE), """
assert.equal(e.entry(0n, 13n), 10n);
assert.equal(e.entry(5n, 9n), 3n);
assert.equal(e.entry(6n, 9n), 3n);
assert.equal(e.entry(-1n, 13n), 0n);
assert.throws(() => e.entry(0n, 2n), WebAssembly.RuntimeError);
assert.throws(() => e.entry(0n, 14n), WebAssembly.RuntimeError);
""")
