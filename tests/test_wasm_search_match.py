"""Checked subslices followed by a byte search and an immediate match."""
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm import direct_wasm_memory as memory
from crank_lang.backends.direct_wasm.wasm_code import CALL, decode
from crank_lang.backends.shared.wasm_binary import OP, _code_start
from crank_lang.frontend.modules import ModuleLoader
import test_wasm_binary
from test_wasm_search_descriptor import emit


SCAN = r"""
import "core:bytes"
import "core:option"

export extern "C" fn entry(first: usize, stop: usize, start: usize) -> usize {
    let data: []u8 = "ab\ncdefghijk\nl"
    mut at = start
    mut total: usize = 0
    while true {
        match bytes.index_of_from(data[first..stop], 10, at) {
            option.Option.Some(end) {
                total += end + 1
                at = end + 1
            }
            option.Option.None { break }
        }
    }
    return total
}
"""

READER = r"""
import "core:lines"
import "core:io_source"

export extern "C" fn entry() -> usize {
    mut heap = system_allocator()
    mut reader = lines.reader(mut heap, 8) catch return 100
    mut input = io_source.Memory { data: "ab\ncdefghijk\nl", used: 0 }
    mut total: usize = 0
    while true {
        let next = lines.next_line(mut reader, mut input) catch return 101
        match next {
            lines.Next.Line { start, end } { total += end - start }
            lines.Next.TooLong { total += 10 }
            lines.Next.End { break }
        }
    }
    return total
}
"""


def measure(source):
    # Count the retained functions after unused search wrappers are pruned.
    module = emit(source)
    ops = [op for body in module._bodies.values() for op, _, _ in decode(body[_code_start(body):-1])]
    return module, ops


class SearchMatch(unittest.TestCase):
    def test_reader_and_short_search_drop_result_stores(self):
        for source in (SCAN, READER):
            with self.subTest(reader=source == READER):
                with patch.object(memory, "matched_byte_search", return_value=None):
                    original, before = measure(source)
                candidate, after = measure(source)
                self.assertLess(len(candidate.encode()), len(original.encode()))
                # This small reader may already inline the search wrapper.
                self.assertLessEqual(after.count(CALL), before.count(CALL))
                self.assertLess(after.count(OP["i64.store"][0]), before.count(OP["i64.store"][0]))
                self.assertEqual(after.count(OP["i64.ctz"][0]), before.count(OP["i64.ctz"][0]))
                if source == SCAN:
                    self.assertLess(after.count(CALL), before.count(CALL))
                    self.assertNotIn(OP["i64.mul"][0], after)

    def test_debug_and_changed_library_keep_the_original_call(self):
        with patch.object(memory, "matched_byte_search", return_value=None):
            debug = emit(SCAN, trap_reports=True).encode()
        self.assertEqual(emit(SCAN, trap_reports=True).encode(), debug)

        original = ModuleLoader.read_source
        bundled = Path(__file__).resolve().parents[1] / "core/bytes.crk"

        def overlay(loader, path):
            text = original(loader, path)
            if path.resolve() == bundled:
                self.assertIn("let at = bytes_find(data, byte, from)", text)
                return text.replace("let at = bytes_find(data, byte, from)", "let at = data.len")
            return text

        with patch.object(ModuleLoader, "read_source", overlay):
            with patch.object(memory, "matched_byte_search", return_value=None):
                control = emit(SCAN)
            changed = emit(SCAN)
            self.assertEqual(changed.encode(), control.encode())
            if shutil.which("node"):
                test_wasm_binary.EngineTests().run_module(changed, "assert.equal(e.entry(0n, 14n, 0n), 0n);")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required")
    def test_subslice_traps_repeated_searches_and_line_refills(self):
        test_wasm_binary.EngineTests().run_module(emit(READER), "assert.equal(e.entry(), 13n);")
        reversed_arms = SCAN.replace("            option.Option.None { break }", "").replace(
            "option.Option.Some(end)", "option.Option.None { break } option.Option.Some(end)")
        for source in (SCAN, reversed_arms, SCAN.replace("option.Option.None { break }", "_ { break }")):
            test_wasm_binary.EngineTests().run_module(emit(source), """
assert.equal(e.entry(0n, 14n, 0n), 16n);
assert.equal(e.entry(1n, 13n, 0n), 14n);
assert.equal(e.entry(2n, 3n, 0n), 1n);
assert.equal(e.entry(2n, 2n, 0n), 0n);
assert.equal(e.entry(0n, 14n, -1n), 0n);
assert.throws(() => e.entry(4n, 3n, 0n), WebAssembly.RuntimeError);
assert.throws(() => e.entry(0n, 15n, 0n), WebAssembly.RuntimeError);
assert.equal(e.entry(0n, 14n, 3n), 13n);
""")
