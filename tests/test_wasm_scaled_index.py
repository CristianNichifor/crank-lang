"""Instruction-level tests for a scaled array address and separated byte fields."""
import shutil
import subprocess
import unittest

from crank_lang.backends.direct_wasm.wasm_tidy import tidy
from crank_lang.backends.shared.wasm_binary import Module, OP, call, const, local_get, local_set, local_tee, memory_op


def i32(value):
    return const(value, "i32")


def clean(code, results=1):
    return tidy(code, 3, results, (), lambda _: (0, 1))[0]


class ScaledAddressTests(unittest.TestCase):
    def test_scatter_address_keeps_the_load_and_removes_the_temporary(self):
        value = local_get(0) + memory_op("i32.load") + i32(255) + OP["i32.and"]
        scale = i32(8) + OP["i32.mul"]
        access = OP["i32.add"] + memory_op("i64.load", offset=8)
        code = value + local_set(1) + local_get(2) + local_get(1) + scale + access
        self.assertEqual(clean(code), value + scale + local_get(2) + access)

    def test_index_survives_another_read_with_wrapping_scale(self):
        scale = i32(-7) + OP["i32.mul"]
        tail = OP["i32.add"] + local_get(1) + OP["i32.xor"]
        code = call(0) + local_set(1) + local_get(2) + local_get(1) + scale + tail
        self.assertEqual(clean(code), call(0) + local_tee(1) + scale + local_get(2) + tail)

    def test_no_reordering_of_effectful_base_or_noncommutative_operation(self):
        for base, combine in ((call(1), "i32.add"), (local_get(2), "i32.sub")):
            code = call(0) + local_set(1) + base + local_get(1) + i32(4) + OP["i32.mul"] + OP[combine]
            self.assertEqual(clean(code), code)


class DelimiterTests(unittest.TestCase):
    def guard(self, low, delimiter, test, extra=b""):
        byte = local_get(0) + memory_op("i32.load8_u", offset=17)
        mask = i32(255) + OP["i32.and"]
        guard = (byte + local_tee(2) + i32(low) + OP["i32.sub"] + mask
                 + local_tee(1) + i32(9) + OP["i32.gt_u"] + b"\x04\x40")
        reject = local_get(2) + i32(delimiter) + OP[test] + b"\x04\x40" + OP["unreachable"] + OP["end"]
        return (b"\x02\x40" + guard + extra + reject + b"\x0c\x01" + OP["end"]
                + local_get(1) + local_set(0) + OP["end"] + local_get(0))

    def test_delimiter_equality_uses_the_same_unmasked_difference(self):
        for low, delimiter, test in ((48, 10, "i32.ne"), (200, 1, "i32.eq"), (48, 255, "i32.ne")):
            with self.subTest(low=low, delimiter=delimiter, test=test):
                code = self.guard(low, delimiter, test)
                actual = clean(code)
                self.assertNotIn(local_tee(2), actual)
                self.assertIn(local_get(1) + i32(delimiter - low) + OP[test], actual)
                self.assertIn(memory_op("i32.load8_u", offset=17), actual)
                self.assertIn(OP["if"] + b"\x40" + OP["unreachable"] + OP["end"], actual)
                self.assertLess(len(actual), len(code))

    def test_other_reads_ordered_tests_and_intervening_calls_keep_original(self):
        for code in (self.guard(48, 10, "i32.gt_u"), self.guard(48, 10, "i32.ne", call(0) + OP["drop"]),
                     self.guard(48, 10, "i32.ne") + local_get(2) + OP["i32.add"]):
            self.assertIn(local_tee(2), clean(code))
            self.assertIn(local_get(2) + i32(10), clean(code))

    @unittest.skipUnless(shutil.which("node"), "Node is required for Wasm execution")
    def test_all_input_bytes_wrapping_addresses_and_traps(self):
        module = Module()
        module.declare_memory(1, export="memory")
        scatter = (local_get(0) + memory_op("i32.load") + i32(255) + OP["i32.and"]
                   + local_set(1) + local_get(2) + local_get(1) + i32(8) + OP["i32.mul"]
                   + OP["i32.add"] + memory_op("i32.load"))
        for name, body in (("digit", self.guard(48, 10, "i32.ne")), ("bucket", scatter)):
            slot = module.declare_function(("i32", "i32", "i32"), "i32", name)
            module.define_function(slot, (), clean(body))
        script = """
const assert = require("node:assert/strict");
const e = new WebAssembly.Instance(new WebAssembly.Module(require("node:fs").readFileSync(0))).exports;
const bytes = new Uint8Array(e.memory.buffer);
for (let n = 0; n < 256; n++) {
    bytes[65535] = n;
    if (n === 10) assert.equal(e.digit(65518, 0, 0), 65518);
    else if (n >= 48 && n <= 57) assert.equal(e.digit(65518, 0, 0), n - 48);
    else assert.throws(() => e.digit(65518, 0, 0), WebAssembly.RuntimeError);
}
assert.throws(() => e.digit(65519, 0, 0), WebAssembly.RuntimeError);
bytes[0] = 1;
bytes[16] = 73;
assert.equal(e.bucket(0, 0, 8), 73);
assert.equal(e.bucket(0, 0, -8), 1);
assert.throws(() => e.bucket(0, 0, 65532), WebAssembly.RuntimeError);
assert.throws(() => e.bucket(65535, 0, -8), WebAssembly.RuntimeError);
"""
        subprocess.run(["node", "-e", script], input=module.encode(), timeout=10, check=True)
