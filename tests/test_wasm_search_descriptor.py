"""A search and subsequent byte views share the stable parameter descriptor."""
import shutil
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm import direct_wasm_memory as memory
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.direct_wasm.wasm_code import MEMORY_COPY, decode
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

PAIRS = """
type Halves { first: []u8, second: []u8 }
fn advance(index: mut usize) -> usize {
    let old = index
    index += 1
    return old
}
fn halve(input: []u8, start: usize) -> Halves {
    mut at = start
    return Halves { first: input[0..advance(mut at)], second: input[at..] }
}
fn trim(input: []u8) -> []u8 {
    return input[1..]
}
export extern "C" fn entry(start: usize) -> usize {
    let parts = halve("abcdef", start)
    mut changing = parts.second[0..]
    if changing.len > 0 { changing = trim(changing) }
    mut value = parts.first.len * 100 + parts.second.len * 10 + changing.len
    if changing.len > 0 { value += (changing[0] as usize) * 1000 }
    return value
}
"""


def emit(source, *, trap_reports=False):
    _, _, checker, diagnostics = compile_source(source)
    if diagnostics:
        raise AssertionError(diagnostics)
    with pass_verify.verification("direct-wasm"):
        backend = DirectWasmBackend(checker)
        backend.trap_reports = trap_reports
        backend.generate()
    return backend.module


class SearchDescriptor(unittest.TestCase):
    def test_split_search_captures_member_without_a_frame_copy(self):
        def baseline(emitter, args):
            return super(memory.MemoryEmitter, emitter).find_byte(args, fields=emitter.view_fields(args[0]))

        def measure():
            copies = []
            define = Module.define_function

            def record(module, index, slots, code, *args, **kwargs):
                ops = [op for op, _, _ in decode(code)]
                if OP["i64.ctz"][0] in ops:
                    copies.append(ops.count(MEMORY_COPY))
                return define(module, index, slots, code, *args, **kwargs)

            with patch.object(Module, "define_function", record):
                return len(emit(SPLIT).encode()), sum(copies)

        with patch.object(memory.MemoryEmitter, "find_byte", baseline):
            size, copies = measure()
        actual, kept = measure()
        self.assertLess(actual, size)
        self.assertLess(kept, copies)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required")
    def test_member_snapshot_precedes_later_arguments_and_their_traps(self):
        source = """
type Row { tag: u64, data: []u8 }
fn separator(row: mut Row) -> u8 {
    row = Row { tag: 1, data: "x" }
    return '/'
}
fn start(row: mut Row, index: usize) -> usize {
    return (row.tag as usize) + index
}
export extern "C" fn entry(index: usize) -> usize {
    mut row = Row { tag: 0, data: "/abcdefgh/xyz" }
    return bytes_find(row.data, separator(mut row), start(mut row, index))
}
"""
        test_wasm_binary.EngineTests().run_module(emit(source), """
assert.equal(e.entry(0n), 9n);
assert.equal(e.entry(8n), 9n);
assert.equal(e.entry(9n), 13n);
assert.throws(() => e.entry(-1n), WebAssembly.RuntimeError);
""")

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
            # A pointer widened for a full-word descriptor store can use
            # i64.load32_u. The search word itself is i64.load at offset zero.
            loads = sum(body.count(memory_op("i32.load")) + body.count(memory_op("i64.load32_u"))
                        + body.count(memory_op("i64.load", offset=8))
                        for body in chunks if OP["i64.ctz"] in body)
            return len(binary), loads

        with patch.object(memory, "searched_slices", return_value=()):
            size, loads = descriptor_loads()
        actual, kept = descriptor_loads()
        self.assertLess(actual, size)
        self.assertGreaterEqual(loads - kept, 4)

    def test_checked_subslices_use_fresh_result_slots(self):
        subslice = memory.MemoryEmitter.subslice

        def via_snapshot(emitter, node, into=None):
            value = subslice(emitter, node)
            return value if into is None else emitter.write(into, value, node.attrs["resolved"])

        for source in (SPLIT, PAIRS):
            with self.subTest(source=source):
                with patch.object(memory.MemoryEmitter, "subslice", via_snapshot):
                    baseline = emit(source).encode()
                self.assertLess(len(emit(source).encode()), len(baseline))

    @unittest.skipUnless(shutil.which("node"), "Node.js is required")
    def test_padded_option_results_with_matches_at_both_ends(self):
        test_wasm_binary.EngineTests().run_module(emit(SPLIT), """
assert.equal(e.entry(97), 6n);  // 'a' starts two rows
assert.equal(e.entry(100), 3n); // 'd' ends one row
assert.equal(e.entry(61), 4n);  // no '='
""")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required")
    def test_result_fields_keep_bound_order_and_rebinding_snapshots(self):
        # The first end advances the second start. Shortening a copy must
        # preserve the second field's length and leave its bytes in place.
        test_wasm_binary.EngineTests().run_module(emit(PAIRS), """
assert.equal(e.entry(0n), 99054n);
assert.equal(e.entry(1n), 100143n);
assert.equal(e.entry(4n), 410n);
assert.equal(e.entry(5n), 500n);
assert.throws(() => e.entry(6n), WebAssembly.RuntimeError);
assert.throws(() => e.entry(7n), WebAssembly.RuntimeError);
assert.throws(() => e.entry(4294967296n), WebAssembly.RuntimeError);
assert.equal(e.entry(1n), 100143n);
""")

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

    def test_trap_pool_only_reports_reachable_range_guards(self):
        message = b"error[R004]: Range is outside its backing storage"
        for bounds, guarded in (("0..data.len", False), ("0..stop", True), ("from..data.len", True)):
            with self.subTest(bounds=bounds):
                source = RANGE.replace("data[at..stop].len", f"at + data[{bounds}].len")
                binary = emit(source, trap_reports=True).encode()
                self.assertEqual(message in binary, guarded)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required")
    def test_fresh_binding_captures_base_before_a_bound_replaces_it(self):
        source = """
type Bits { data: []u8 }
fn renew(b: mut Bits) -> usize {
    b = Bits { data: "x" }
    return 1
}
export extern "C" fn entry() -> usize {
    mut b = Bits { data: "abc" }
    mut rest = b.data[renew(mut b)..]
    return rest.len * 1000 + (rest[0] as usize) + b.data.len
}
"""
        test_wasm_binary.EngineTests().run_module(emit(source), "assert.equal(e.entry(), 2099n);")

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
