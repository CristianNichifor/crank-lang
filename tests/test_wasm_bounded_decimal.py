"""Checked decimal accumulation needs at most ten zero-extended inputs."""
import shutil
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm import wasm_tidy
from crank_lang.backends.direct_wasm.wasm_code import decode
from crank_lang.backends.shared.wasm_binary import (
    Module, OP, const, local_get, local_set, local_tee,
)
import test_wasm_binary
from test_wasm_byte_count import emit


SCAN = """
export extern "C" fn entry(data: []u8) -> u64 {
    mut at: usize = 0
    mut digits: usize = 0
    mut value: u64 = 0
    while at < data.len {
        let digit = int.wrapping_sub(data[at], '0')
        if digit > 9 { break }
        if digits == 10 { return 100 }
        value = value * 10 + (digit as u64)
        digits += 1
        at += 1
    }
    return value
}
"""


def number(n):
    return const(n, "i64")


IF = b"\x04\x40"
TRAP = IF + OP["unreachable"] + OP["end"]
CHECK = number(((1 << 64) - 1) // 10) + OP["i64.gt_u"] + TRAP


def loop(*, limit=10, seed=0, prefix=b"", suffix=b"", save_product=False, handler=None):
    value, count, saved = 1, 2, 3
    if handler is None:
        handler = local_get(0) + IF + OP["nop"] + OP["end"] + local_get(value) + OP["return"]
    operand = local_get(0) + OP["i64.extend_i32_u"]
    tee = local_tee(saved)
    return (number(0) + local_set(count) + number(seed) + local_set(value)
            + b"\x02\x40\x03\x40" + prefix
            + local_get(count) + number(limit) + OP["i64.eq"] + IF + handler + OP["end"]
            + local_get(value) + CHECK + local_get(value) + number(10) + OP["i64.mul"]
            + (tee + operand if save_product else operand + tee)
            + OP["i64.add"] + local_tee(value) + local_get(saved) + OP["i64.lt_u"] + TRAP
            + local_get(count) + number(1) + OP["i64.add"] + local_tee(count) + OP["i64.eqz"] + TRAP
            + suffix + b"\x0c\x00\x0b\x0b" + local_get(value))


def rewrite(code):
    return b"".join(row[2] for row in wasm_tidy._bounded_accumulator(decode(code)))


class DecimalAccumulator(unittest.TestCase):
    def test_scanner_reaches_the_pass_and_keeps_the_length_limit(self):
        with patch.object(wasm_tidy, "_bounded_accumulator", side_effect=lambda rows: rows):
            original = emit(SCAN).encode()
        candidate = emit(SCAN).encode()
        self.assertIn(CHECK, original)
        self.assertNotIn(CHECK, candidate)
        self.assertLess(len(candidate), len(original))
        self.assertIn(CHECK, emit(SCAN.replace("digits == 10", "digits == 11")).encode())

    def test_zero_initializers_in_the_opposite_arm_do_not_dominate_the_loop(self):
        # Keep a conditional exit so the block survives earlier cleanup.
        body = loop(prefix=local_get(0) + b"\x0d\x01")
        block = OP["block"] + b"\x40"
        code = (number(-1) + local_set(1) + local_get(0) + IF
                + body.replace(block, OP["else"] + block, 1)
                + OP["drop"] + OP["end"] + local_get(1))
        self.assertEqual(rewrite(code), code)
        actual, slots = wasm_tidy.tidy(code, 1, 1, ("i64",) * 3, lambda _: (0, 0))
        self.assertIn(CHECK, actual)
        if shutil.which("node"):
            module = Module()
            index = module.declare_function(("i32",), "i64", export="conditional")
            module.define_function(index, slots, actual)
            test_wasm_binary.EngineTests().run_module(module, """
assert.equal(e.conditional(1), 0n);
assert.throws(() => e.conditional(0), WebAssembly.RuntimeError);
""")

    def test_missing_proofs_leave_all_checks(self):
        for code in (
            loop(limit=11), loop(seed=1),
            loop(prefix=number(0) + local_set(2)), loop(suffix=number(3) + local_set(1)),
            loop(suffix=number(0) + local_set(2)),
            loop(handler=b"\x0c\x00" + local_get(1) + OP["return"]),
            loop(handler=local_get(1) + OP["return"] + OP["else"]),
            loop().replace(OP["i64.extend_i32_u"], OP["i64.extend_i32_s"]),
            loop().replace(local_tee(3), local_tee(2)),
            loop().replace(number(10) + OP["i64.mul"], number(11) + OP["i64.mul"]),
            loop().replace(CHECK, CHECK.replace(OP["unreachable"], OP["nop"])),
        ):
            with self.subTest(code=code.hex()):
                self.assertEqual(rewrite(code), code)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required")
    def test_either_saved_operand_and_full_unsigned_range(self):
        module = Module()
        for name, code in (("original", loop()), ("product", rewrite(loop(save_product=True))),
                           ("input", rewrite(loop())), ("eleven", rewrite(loop(limit=11)))):
            if name in ("input", "product"):
                self.assertEqual(len(loop()) - len(code), 29)
            index = module.declare_function(("i32",), "i64", export=name)
            module.define_function(index, ("i64",) * 3, code)
        test_wasm_binary.EngineTests().run_module(module, """
for (const n of [0, 9, 255, 0x80000000, 0xffffffff]) {
    const expected = BigInt(n) * 1111111111n;
    for (const f of [e.original, e.product, e.input]) assert.equal(f(n), expected);
}
assert.throws(() => e.eleven(-1), WebAssembly.RuntimeError);
""")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required")
    def test_rejection_and_delimiter_still_exit(self):
        test_wasm_binary.EngineTests().run_module(emit(SCAN), """
e.memory.grow(1);
for (const [digits, expected] of [["", 0n], ["9999999999", 9999999999n],
                                  ["1234,56", 1234n], ["01234567890", 100n]]) {
    const offset = e.memory.buffer.byteLength - digits.length;
    new Uint8Array(e.memory.buffer, offset).set(Buffer.from(digits));
    assert.equal(e.entry(offset, digits.length), expected);
}
""")
