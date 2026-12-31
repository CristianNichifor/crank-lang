"""The word prefix of a wrapping byte count agrees with scalar iteration."""
import base64
import shutil
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm import wasm_byte_count
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.direct_wasm.wasm_code import decode
from crank_lang.backends.shared.wasm_binary import Module, OP, memory_op
from crank_lang.frontend.frontend import compile_source
from crank_lang.ir import pass_verify
import test_wasm_binary


COUNT = """
export extern "C" fn entry(data: []u8, seed: usize) -> usize {
    mut count = seed
    for byte in data {
        if byte == 10 { count = int.wrapping_add(count, 1) }
    }
    return count
}
"""


def emit(source, *, debug=False):
    _, _, checker, diagnostics = compile_source(source)
    if diagnostics:
        raise AssertionError(diagnostics)
    with pass_verify.verification("direct-wasm"):
        backend = DirectWasmBackend(checker)
        backend.line_table = backend.trap_reports = debug
        backend.generate()
    return backend.module


class ByteCountTests(unittest.TestCase):
    def test_exact_byte_count_has_unaligned_word_load_and_scalar_tail(self):
        chunks = []
        define = Module.define_function

        def record(module, index, slots, code, *args, **kwargs):
            chunks.append([raw for _, _, raw in decode(code)])
            return define(module, index, slots, code, *args, **kwargs)

        with patch.object(Module, "define_function", record):
            emit(COUNT)
        body, = (body for body in chunks if OP["i64.popcnt"] in body)
        self.assertIn(memory_op("i64.load", 0), body)
        self.assertIn(memory_op("i32.load8_u"), body)
        self.assertLess(body.index(OP["i64.popcnt"]), body.index(memory_op("i32.load8_u")))

    def test_similar_loops_keep_scalar_semantics(self):
        for source in (
            COUNT.replace("byte == 10", "byte != 10"),
            COUNT.replace("byte == 10", "seed == 10"),
            COUNT.replace("byte == 10", "byte == byte"),
            COUNT.replace("count = int.wrapping_add(count, 1)", "count += 1"),
            COUNT.replace("wrapping_add(count, 1)", "wrapping_add(seed, 1)"),
            COUNT.replace("wrapping_add(count, 1)", "wrapping_add(count, 2)"),
            COUNT.replace("1) }", "1) } else { count = 0 }"),
            COUNT.replace("1) }", "1) break }"),
            COUNT.replace("[]u8", "[]u16"),
            COUNT.replace("[]u8", "mut []u8"),
            COUNT.replace("usize", "u32"),
            COUNT.replace("for byte", "touch(mut count) for byte")
                 + "fn touch(n: mut usize) { n += 1 }",
        ):
            with self.subTest(source=source):
                with patch.object(wasm_byte_count, "count_prefix", return_value=b""):
                    baseline = emit(source).encode()
                self.assertEqual(emit(source).encode(), baseline)
        with patch.object(wasm_byte_count, "count_prefix", return_value=b""):
            baseline = emit(COUNT, debug=True).encode()
        self.assertEqual(emit(COUNT, debug=True).encode(), baseline)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required")
    def test_word_and_tail_matches_at_memory_end_and_wrapping_seed(self):
        source = (COUNT + COUNT.replace("entry", "zero").replace("byte == 10", "0 == byte")
                  + COUNT.replace("entry", "high").replace("10", "255").replace("usize", "u64")
                  + COUNT.replace("entry", "checked").replace("count = int.wrapping_add(count, 1)", "count += 1"))
        with patch.object(wasm_byte_count, "count_prefix", return_value=b""):
            scalar = base64.b64encode(emit(source).encode()).decode("ascii")
        script = """
const scalar = new WebAssembly.Instance(new WebAssembly.Module(Buffer.from("SCALAR", "base64"))).exports;
e.memory.grow(1);
scalar.memory.grow(1);
const end = e.memory.buffer.byteLength;
assert.equal(scalar.memory.buffer.byteLength, end);
assert.equal(e.entry(0, 0, 19n), 19n);
assert.throws(() => e.entry(end - 7, 8, 0n), WebAssembly.RuntimeError);
for (const [needle, name] of [[10, "entry"], [0, "zero"], [255, "high"]]) {
    const scan = e[name];
    for (let size = 0; size <= 65; ++size) {
        const input = new Uint8Array(e.memory.buffer, end - size);
        const check = () => {
            const count = input.reduce((n, byte) => n + (byte === needle), 0);
            new Uint8Array(scalar.memory.buffer, input.byteOffset).set(input);
            const actual = scan(input.byteOffset, size, -3n);
            assert.equal(actual, scalar[name](input.byteOffset, size, -3n));
            assert.equal(actual, BigInt(count) - 3n);
        };
        input.fill(needle);
        check();
        input.fill(needle ^ 1);
        check();
        for (let i = 0; i < size; i += 2) input[i] = needle;
        check();
        for (let i = 0; i < size; ++i) input[i] = (needle + i * 129) & 255;
        check();
    }
    // A hit followed by a near miss exercises carry isolation in every lane.
    const input = new Uint8Array(e.memory.buffer, end - 16);
    for (let lane = 0; lane < 8; ++lane) {
        for (let other = 0; other < 256; ++other) {
            input.fill(other);
            input[lane] = needle;
            assert.equal(scan(input.byteOffset, input.length, 0n), other === needle ? 16n : 1n);
        }
    }
}
new Uint8Array(e.memory.buffer, end - 8).fill(10);
assert.throws(() => e.checked(end - 8, 8, -1n), WebAssembly.RuntimeError);
assert.equal(e.entry(end - 8, 8, -1n), 7n);
"""
        test_wasm_binary.EngineTests().run_module(emit(source), script.replace("SCALAR", scalar))
