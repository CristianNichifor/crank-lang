"""Scaled masked table lookups keep wrapping addresses and the same memory access."""
import shutil
import unittest

from crank_lang.backends.direct_wasm.wasm_code import decode
from crank_lang.backends.shared.wasm_binary import Module, OP, call, const, local_get, memory_op
import test_wasm_binary
from test_wasm_scaled_index import clean, i32


def lookup(row=1536, shift=8, mask=255, stride=4):
    field = local_get(0) + i32(shift) + OP["i32.shr_u"] + i32(mask) + OP["i32.and"]
    if row is not None:
        field = i32(row) + field + OP["i32.add"]
    return field + i32(stride) + OP["i32.mul"]


class ScaledField(unittest.TestCase):
    def test_row_scale_folds_after_widened_index_narrows(self):
        for row, shift in ((1536, 8), (1280, 16), (512, 8), (256, 16)):
            source = (const(row, "i64") + local_get(0) + i32(shift) + OP["i32.shr_u"]
                      + i32(255) + OP["i32.and"] + OP["i64.extend_i32_u"]
                      + OP["i64.add"] + OP["i32.wrap_i64"] + i32(4) + OP["i32.mul"])
            expected = (i32(row * 4) + local_get(0) + i32(shift - 2) + OP["i32.shr_u"]
                        + i32(1020) + OP["i32.and"] + OP["i32.add"])
            self.assertEqual(clean(source), expected)
            self.assertEqual(len(decode(lookup(row, shift))) - len(decode(expected)), 2)
            self.assertEqual(clean(expected), expected)

    def test_larger_scaled_immediates_do_not_grow_the_body(self):
        body = lookup(row=3, shift=31, mask=3, stride=1 << 27)
        self.assertEqual(clean(body), body)

    def test_effects_and_other_operations_are_barriers(self):
        for body in (lookup(shift=1), lookup(stride=3), lookup(stride=-4), lookup(stride=0),
                     lookup().replace(OP["i32.shr_u"], OP["i32.shr_s"]),
                     lookup().replace(OP["i32.and"], OP["i32.or"]),
                     lookup().replace(local_get(0), call(1)),
                     lookup().replace(i32(1536), local_get(1)),
                     lookup().replace(i32(255), local_get(2))):
            self.assertEqual(clean(body), body)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required")
    def test_wrapping_offsets_and_unaligned_loads_match(self):
        module = Module()
        module.declare_memory(1, export="memory")
        cases = ((1536, 8, 255, 4), (256, 16, 255, 4), (None, 2, 255, 4),
                 (-1, 31, 255, 8), (0x40000000, 40, -1, 4), (15, 5, 0x81000001, 16))
        for i, operands in enumerate(cases):
            body = lookup(*operands)
            folded = clean(body)
            self.assertLess(len(decode(folded)), len(decode(body)))
            self.assertLessEqual(len(folded), len(body))
            for prefix, code in (("original", body), ("folded", folded)):
                fn = module.declare_function(("i32",), "i32", prefix + str(i))
                module.define_function(fn, (), code)
                fn = module.declare_function(("i32", "i32"), "i32", prefix + "load" + str(i))
                reader = local_get(1) + body + OP["i32.add"] + memory_op("i32.load", offset=1)
                module.define_function(fn, (), reader if prefix == "original" else clean(reader))
        test_wasm_binary.EngineTests().run_module(module, """
const data = new Uint8Array(e.memory.buffer);
for (let i = 0; i < data.length; i++) data[i] = i ^ (i >>> 8);
for (let i = 0; i < 6; i++) {
    for (let b = 0; b < 256; b++) {
        const word = ((b ^ 255) << 24) | (b << 16) | (b << 8) | 255;
        const offset = e["original" + i](word);
        assert.equal(e["folded" + i](word), offset);
        for (const address of [0, 65531, 65532, -1]) {
            const base = (address - offset) | 0;
            const before = e["originalload" + i], after = e["foldedload" + i];
            if (address < 0 || address > 65531) {
                for (const fn of [before, after]) assert.throws(() => fn(word, base), WebAssembly.RuntimeError);
            } else assert.equal(before(word, base), after(word, base));
        }
    }
}
""")
