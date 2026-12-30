"""A proven literal index needs no scaling at run time in Direct Wasm."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from crank_lang.backends.direct_wasm import direct_wasm
from crank_lang.backends.direct_wasm.wasm_code import decode
from crank_lang.backends.direct_wasm.wasm_tidy import tidy
from crank_lang.backends.shared.wasm_binary import Module, OP, call, const, local_get, memory_op
from tools.checks.conformance import checked

NODE = shutil.which("node")
WRAP, MUL, ADD = OP["i32.wrap_i64"], OP["i32.mul"], OP["i32.add"]
LOAD = memory_op("i32.load")
IF_I32, ELSE, END = b"\x04\x7f", b"\x05", b"\x0b"

# The shape of report() in benchmarks/programs/sort: the loop caches the slice
# fields, and the length test proves the literal index.
SOURCE = """fn ends(sorted: []u32) -> u32 {
    mut total: u32 = 0
    for i in 0..sorted.len { total = int.wrapping_add(total, sorted[i]) }
    mut low: u32 = 0
    if sorted.len > 0 { low = sorted[0] }
    return int.wrapping_add(total, low)
}

fn main() -> i32 {
    let items = [3]u32 { 5, 7, 9 }
    return ends(view(items)) as i32
}
"""


def clean(code):
    return tidy(code, 1, 1, (), lambda index: (0, 1))[0]


def element(index, stride):
    """The address of a proven literal element, as cached_element() emits it."""
    return local_get(0) + const(index, "i64") + WRAP + const(stride, "i32") + MUL + ADD


def constant_products(code):
    ops = [item[0] for item in decode(code)]
    return sum(ops[at:at + 3] == [0x41, 0x41, 0x6c] for at in range(len(ops)))


class ConstantProductTests(unittest.TestCase):
    def test_first_element_is_read_at_the_base(self):
        for stride in (2, 4, 8, 16, 24):
            with self.subTest(stride=stride):
                self.assertEqual(clean(element(0, stride) + LOAD), local_get(0) + LOAD)

    def test_other_elements_keep_one_addition(self):
        for index, stride in ((1, 4), (3, 4), (2, 24), (255, 8)):
            with self.subTest(index=index, stride=stride):
                self.assertEqual(clean(element(index, stride) + LOAD),
                                 local_get(0) + const(index * stride, "i32") + ADD + LOAD)

    def test_product_wraps_to_32_bits(self):
        for left, right, product in ((1 << 30, 8, 0), (65536, 65537, 65536), (-1, 4, -4), (-3, -5, 15),
                                     (1 << 30, 2, -(1 << 31)), (-(1 << 31), -1, -(1 << 31))):
            with self.subTest(left=left, right=right):
                self.assertEqual(clean(const(left, "i32") + const(right, "i32") + MUL), const(product, "i32"))

    def test_other_products_stay(self):
        three, four = const(3, "i32"), const(4, "i32")
        for code in (local_get(0) + four + MUL,
                     three + local_get(0) + MUL,
                     local_get(0) + three + MUL + four + MUL,
                     # The access may trap and the call may have effects.
                     three + LOAD + four + MUL,
                     call(0) + four + MUL,
                     # Each arm supplies a different right operand.
                     three + local_get(0) + IF_I32 + four + ELSE + const(5, "i32") + END + MUL,
                     # Neither a division nor the 64-bit product is this fold.
                     three + four + OP["i32.div_s"],
                     three + const(0, "i32") + OP["i32.div_u"],
                     const(3, "i64") + const(4, "i64") + OP["i64.mul"]):
            with self.subTest(code=code):
                self.assertEqual(clean(code), code)

    def test_proven_literal_index_reaches_the_pass_and_loses_its_product(self):
        bodies = []

        def record(code, *rest):
            result = tidy(code, *rest)
            bodies.append((code, result[0]))
            return result

        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "ends.crk"
            source.write_text(SOURCE)
            backend = direct_wasm.DirectWasmBackend(checked(source))
            backend.audit_ir = True
            with mock.patch.object(direct_wasm, "tidy", record):
                backend.generate()
        # An untyped literal index is an i32, which index_value() widens before
        # indexed_offset() wraps it. The tidy pass must see through both.
        scaled = const(0, "i32") + OP["i64.extend_i32_s"] + WRAP + const(4, "i32") + MUL
        witnesses = [after for before, after in bodies if scaled in before]
        self.assertTrue(witnesses, "no recorded body scales the literal index of sorted[0]")
        for after in witnesses:
            self.assertNotIn(scaled, after)
        for _, after in bodies:
            self.assertEqual(constant_products(after), 0)

    @unittest.skipUnless(NODE, "Node.js is required")
    def test_values_and_traps_match(self):
        module = Module()
        module.declare_memory(1, export="memory")
        for index in (0, 3):
            code = element(index, 4) + LOAD
            for name, body in (("original", code), ("folded", clean(code))):
                function = module.declare_function(("i32",), "i32", f"{name}{index}")
                module.define_function(function, (), body)
        script = """
const assert = require("node:assert/strict");
const e = new WebAssembly.Instance(new WebAssembly.Module(require("node:fs").readFileSync(0))).exports;
const words = new Int32Array(e.memory.buffer);
for (let i = 0; i < words.length; i++) words[i] = Math.imul(i, 2654435761);
for (const index of [0, 3]) {
    const original = e["original" + index], folded = e["folded" + index];
    const last = 65532 - index * 4;
    for (const base of [0, 4, 1000, last]) {
        assert.equal(folded(base), original(base));
        assert.equal(folded(base), words[base / 4 + index]);
    }
    for (const f of [original, folded]) assert.throws(() => f(last + 4), WebAssembly.RuntimeError);
    // The address addition wraps in both forms.
    if (index) assert.equal(folded(-12), original(-12));
}
"""
        subprocess.run([NODE, "-e", script], input=module.encode(), timeout=10, check=True)


if __name__ == "__main__":
    unittest.main()
