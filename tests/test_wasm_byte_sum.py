"""Word-sized wrapping byte sums preserve the scalar loop's results."""
import base64
import shutil
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm import wasm_byte_count
from crank_lang.backends.direct_wasm.wasm_code import decode
from crank_lang.backends.shared.wasm_binary import Module, OP, const, memory_op
import test_wasm_binary
from test_wasm_byte_count import emit


SUM = """
export extern "C" fn entry(data: []u8, seed: u64) -> u64 {
    mut total = seed
    for byte in data { total = int.wrapping_add(total, byte as u64) }
    return total
}
"""

TWICE = """
fn sum(data: []u8) -> u64 {
    mut total: u64 = 0
    for byte in data { total = int.wrapping_add(total, byte as u64) }
    return total
}

export extern "C" fn twice(data: []u8, repeats: u32) -> u64 {
    mut remaining = repeats
    mut value: u64 = 0
    while remaining > 0 {
        value = int.wrapping_add(value, sum(data))
        value = int.wrapping_add(value, sum(data))
        remaining -= 1
    }
    return value
}
"""


class ByteSumTests(unittest.TestCase):
    def test_hot_calls_share_one_word_loop_and_short_slice_fallback(self):
        chunks = []
        define = Module.define_function

        def record(module, index, slots, code, *args, **kwargs):
            chunks.append([raw for _, _, raw in decode(code)])
            return define(module, index, slots, code, *args, **kwargs)

        with patch.object(Module, 'define_function', record):
            candidate = emit(TWICE).encode()
        factor = const(0x0001000100010001, 'i64')
        body, = (body for body in chunks if factor in body)
        self.assertEqual(body.count(factor), 1)
        self.assertIn(OP['i64.mul'], body)
        self.assertLess(body.index(memory_op('i64.load', 0)), body.index(memory_op('i64.load8_u')))
        with patch.object(wasm_byte_count, 'count_prefix', return_value=b''):
            baseline = emit(TWICE).encode()
        self.assertLessEqual(len(candidate) - len(baseline), 120)

    @unittest.skipUnless(shutil.which('node'), 'Node.js is required')
    def test_partial_words_do_not_enter_the_short_slice_loop(self):
        # Instrument the scalar load only. A seven-byte view must hit it,
        # whereas all eight alignments of longer views must avoid it.
        define = Module.define_function

        def trap_scalar(module, index, slots, code, *args, **kwargs):
            if const(0x0001000100010001, 'i64') in code:
                code = b''.join(OP['unreachable'] if raw == memory_op('i64.load8_u') else raw
                                for _, _, raw in decode(code))
            return define(module, index, slots, code, *args, **kwargs)

        with patch.object(Module, 'define_function', trap_scalar):
            module = emit(SUM)
        test_wasm_binary.EngineTests().run_module(module, """
e.memory.grow(1);
const end = e.memory.buffer.byteLength;
assert.throws(() => e.entry(end - 7, 7, 0n), WebAssembly.RuntimeError);
assert.equal(e.entry(end, 0, 7n), 7n);
for (const base of [8, 16, 256, 4096]) {
    for (let size = base; size < base + 8; ++size) {
        const input = new Uint8Array(e.memory.buffer, end - size);
        input.fill(255);
        // Distinguish the eight lanes of the first word on every alignment.
        for (let i = 0; i < 8; ++i) input[i] = 1 << i;
        const expected = BigInt((size - 8) * 255 + 255);
        assert.equal(e.entry(end - size, size, -1n), expected - 1n);
    }
}
""")

    def test_changed_data_control_flow_and_debug_stay_scalar(self):
        for source in (
            SUM.replace('total = int.wrapping_add(total, byte as u64)', 'total += byte as u64'),
            SUM.replace('byte as u64', 'data[0] as u64'),
            SUM.replace('byte as u64', 'seed'),
            SUM.replace('int.wrapping_add(total', 'int.wrapping_add(seed'),
            SUM.replace('u64', 'u32'),
            SUM.replace('[]u8', '[]u16'),
            SUM.replace('[]u8', 'mut []u8'),
            SUM.replace('for byte', 'touch(mut total) for byte') + 'fn touch(n: mut u64) { n += 1 }',
            SUM.replace('byte as u64) }', 'byte as u64) break }'),
        ):
            with self.subTest(source=source):
                with patch.object(wasm_byte_count, 'count_prefix', return_value=b''):
                    baseline = emit(source).encode()
                self.assertEqual(emit(source).encode(), baseline)
        with patch.object(wasm_byte_count, 'count_prefix', return_value=b''):
            baseline = emit(SUM, debug=True).encode()
        self.assertEqual(emit(SUM, debug=True).encode(), baseline)

    @unittest.skipUnless(shutil.which('node'), 'Node.js is required')
    def test_wrapping_sums_and_exact_end_agree_with_scalar(self):
        source = SUM + TWICE + SUM.replace('entry', 'size').replace('u64', 'usize')
        with patch.object(wasm_byte_count, 'count_prefix', return_value=b''):
            scalar = base64.b64encode(emit(source).encode()).decode('ascii')
        script = """
const old = new WebAssembly.Instance(new WebAssembly.Module(Buffer.from("SCALAR","base64"))).exports;
e.memory.grow(1);
old.memory.grow(1);
const end = e.memory.buffer.byteLength;
assert.equal(end, old.memory.buffer.byteLength);
for (let size = 0; size <= 65; ++size) {
    const input = new Uint8Array(e.memory.buffer, end - size);
    for (const fill of [0, 255, null]) {
        if (fill === null) {
            for (let i = 0; i < size; ++i) input[i] = (i * 193 + size) & 255;
        } else input.fill(fill);
        const sum = input.reduce((value, byte) => value + BigInt(byte), 0n);
        new Uint8Array(old.memory.buffer, end - size).set(input);
        for (const seed of [0n, -1n, 0x7fffffffffffffffn]) {
            const actual = e.entry(end - size, size, seed);
            assert.equal(actual, BigInt.asIntN(64, sum + seed));
            assert.equal(actual, old.entry(end - size, size, seed));
            assert.equal(actual, e.size(end - size, size, seed));
        }
        assert.equal(e.twice(end - size, size, 3), sum * 6n);
    }
}
for (const mod of [old, e]) {
    assert.throws(() => mod.entry(end - 7, 8, 0n), WebAssembly.RuntimeError);
}
"""
        test_wasm_binary.EngineTests().run_module(emit(source), script.replace('SCALAR', scalar))
