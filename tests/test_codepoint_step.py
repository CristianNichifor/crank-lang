"""Direct Wasm steps code points with one width decision: the advance chain
folds into the item chain, a masked shift amount needs no guard, and a byte
kept by local.set is reused like one kept by local.tee."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from crank_lang.backends.direct_wasm.wasm_binary import OP, const, local_get, local_set, local_tee, memory_op
from crank_lang.backends.direct_wasm.wasm_code import decode, drop_masked_range_checks, reuse_checked_byte_loads, thread_width_chains

VOID = b"\x40"
LT_U = b"\x49"


def checked_byte(cursor, index, descriptor, value, keep=local_tee):
    return (local_get(cursor) + local_tee(index) + local_get(descriptor) + memory_op("i64.load", offset=8)
            + OP["i64.ge_u"] + OP["if"] + VOID + OP["unreachable"] + OP["end"]
            + local_get(descriptor) + memory_op("i32.load", offset=0) + local_get(index)
            + OP["i32.wrap_i64"] + OP["i32.add"] + memory_op("i32.load8_u", offset=0) + keep(value))


def count(code, opcode):
    return sum(1 for op, _, _ in decode(code) if op == opcode)


def guard(local, limit):
    return (local_get(local) + const(limit, "i32") + OP["i32.ge_u"]
            + OP["if"] + VOID + OP["unreachable"] + OP["end"])


def masked(mask, limit):
    return (local_get(0) + const(mask, "i32") + OP["i32.and"] + local_set(1)
            + guard(1, limit) + OP["end"])


def arm(limit, local, body, depth=1, kind=local_get):
    return (kind(local) + const(limit, "i32") + LT_U + OP["if"] + VOID + body
            + OP["br"] + bytes([depth]) + OP["end"])


def chains(second_limits=(128, 224, 240), between=b""):
    """item: block i32 over byte 3 kept by tee; advance: block i64 over local.get 3; local.tee 9."""
    item = (OP["block"] + b"\x7f" + local_get(0) + memory_op("i32.load8_u", offset=0)
            + arm(128, 3, local_get(3), kind=local_tee)
            + arm(224, 3, local_get(3) + const(31, "i32") + OP["i32.and"])
            + arm(240, 3, local_get(3) + const(15, "i32") + OP["i32.and"])
            + local_get(3) + const(7, "i32") + OP["i32.and"] + OP["br"] + b"\x00" + OP["end"] + local_set(5))
    width = lambda n: local_get(4) + const(n, "i64") + OP["i64.add"]
    first, *rest = second_limits
    advance = (OP["block"] + b"\x7e" + local_get(3) + arm(first, 9, width(1), kind=local_tee)
               + b"".join(arm(limit, 9, width(n)) for limit, n in zip(rest, (2, 3)))
               + width(4) + OP["br"] + b"\x00" + OP["end"] + local_set(4))
    return item + between + advance + OP["end"]


class ThreadWidthChainTests(unittest.TestCase):
    def test_second_chain_folds_into_the_first(self):
        code = thread_width_chains(chains())
        self.assertEqual(count(code, 0x49), 3)
        self.assertEqual(count(code, 0x7c), 4)
        self.assertEqual(count(code, 0x02), 0)
        self.assertEqual(count(code, 0x05), 3)
        self.assertEqual(count(code, 0x0c), 0)

    def test_different_widths_keep_both_chains(self):
        code = chains((128, 224, 248))
        self.assertEqual(thread_width_chains(code), code)

    def test_arm_with_an_extra_value_keeps_both(self):
        code = chains()
        extra = code.replace(local_get(3) + const(31, "i32"), local_get(3) + local_get(3) + const(31, "i32"), 1)
        self.assertNotEqual(extra, code)
        self.assertEqual(thread_width_chains(extra), extra)

    def test_code_between_the_chains_keeps_both(self):
        code = chains(between=const(0, "i64") + local_set(4))
        self.assertEqual(thread_width_chains(code), code)


class MaskedRangeCheckTests(unittest.TestCase):
    def test_mask_below_the_limit_drops_the_guard(self):
        code = drop_masked_range_checks(masked(30, 32))
        self.assertEqual(count(code, OP["unreachable"][0]), 0)

    def test_mask_at_the_limit_keeps_the_guard(self):
        code = masked(32, 32)
        self.assertEqual(drop_masked_range_checks(code), code)

    def test_negative_mask_keeps_the_guard(self):
        code = masked(-1, 32)
        self.assertEqual(drop_masked_range_checks(code), code)


class ReuseByteKeptBySetTests(unittest.TestCase):
    def test_set_byte_reuses_the_first_load(self):
        first = OP["block"] + b"\x7f" + checked_byte(0, 2, 1, 3) + OP["br"] + b"\x00" + OP["end"] + local_set(4)
        second = checked_byte(0, 5, 1, 6, keep=local_set) + OP["end"]
        code = reuse_checked_byte_loads(first + second)
        self.assertEqual(count(code, 0x2d), 1)
        self.assertIn(local_get(3) + local_set(6), code)


if __name__ == "__main__":
    unittest.main()
