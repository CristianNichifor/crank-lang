"""A parser can reuse its loop's immutable input fields in a word load and result."""
import shutil
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm import direct_wasm_memory as memory
from crank_lang.backends.direct_wasm.wasm_code import decode
from crank_lang.backends.shared.wasm_binary import Module, memory_op
from crank_lang.ir.ir_verify import IRInvariantError
from test_wasm_search_descriptor import emit
import test_wasm_binary


PARSER = """
error Issue { Short = "short" }
type Item { name: []u8, value: u32 }
fn parse(bytes: []u8, from: usize, at: usize) -> Issue!Item {
    mut pos = from
    mut value: u32 = 0
    while pos < bytes.len {
        let c = bytes[pos]
        if c == 0 { break }
        value ^= c as u32
        pos += 1
    }
    if pos == from { fail Issue.Short }
    let val = load_little_endian(bytes, u32, at)
    return Item { name: bytes[from..pos], value: val ^ value }
}
export extern "C" fn entry(from: usize, at: usize) -> u64 {
    let item = parse("012345678901234567890", from, at) catch |why| { return 1 }
    return (item.name.len as u64) ^ (item.value as u64)
}
"""


class ParserViews(unittest.TestCase):
    def test_parser_loads_fewer_descriptor_fields(self):
        define = Module.define_function

        def measure():
            loads = []
            def record(module, index, slots, code, *args, **kwargs):
                loads.extend(raw for _, _, raw in decode(code)
                             if raw in (memory_op("i32.load"), memory_op("i64.load", offset=8)))
                return define(module, index, slots, code, *args, **kwargs)
            with patch.object(Module, "define_function", record):
                binary = emit(PARSER).encode()
            return len(binary), len(loads)

        with patch.object(memory.MemoryEmitter, "view_fields", return_value=None):
            size, loads = measure()
        actual, kept = measure()
        self.assertLess(actual, size)
        self.assertLess(kept, loads)

    def test_audit_replays_word_and_subslice_fields(self):
        lookup = memory.MemoryEmitter.cached_slice
        view_fields = memory.MemoryEmitter.view_fields
        for bad in (1, 2):
            seen = 0
            def swap(emitter, source):
                nonlocal seen
                seen += 1
                if seen != bad:
                    return view_fields(emitter, source)
                fields = lookup(emitter, source)
                with patch.object(emitter, "cached_slice", return_value=fields[::-1]):
                    return view_fields(emitter, source)
            with self.subTest(use=bad), patch.object(memory.MemoryEmitter, "view_fields", swap), \
                    self.assertRaisesRegex(IRInvariantError, "another descriptor"):
                emit(PARSER)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required")
    def test_failure_precedes_word_trap_and_exact_end_succeeds(self):
        test_wasm_binary.EngineTests().run_module(emit(PARSER), """
assert.equal(e.entry(21n, -1n), 1n);
assert.equal(e.entry(20n, 17n), 1n ^ 0x30393837n ^ 48n);
assert.throws(() => e.entry(20n, 18n), WebAssembly.RuntimeError);
assert.throws(() => e.entry(20n, -1n), WebAssembly.RuntimeError);
""")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required")
    def test_offset_advances_once_before_returning_view(self):
        source = """
fn advance(index: mut usize) -> usize {
    let old = index
    index += 1
    return old
}
fn tail(data: []u8, start: usize) -> usize {
    mut at = start
    while at < data.len and data[at] == ' ' { at += 1 }
    let word = load_little_endian(data, u16, advance(mut at))
    return (word as usize) + data[at..].len
}
export extern "C" fn entry(start: usize) -> usize { return tail("  abc", start) }
"""
        test_wasm_binary.EngineTests().run_module(emit(source), """
assert.equal(e.entry(0n), 0x6261n + 2n);
assert.equal(e.entry(3n), 0x6362n + 1n);
assert.throws(() => e.entry(4n), WebAssembly.RuntimeError);
""")
