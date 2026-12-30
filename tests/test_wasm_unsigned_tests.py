"""#488: tidy() drops masks a zero-extending load makes redundant and narrows
more comparisons of a widened u32 with a constant. Loads and traps stay."""
import unittest

from crank_lang.backends.shared.wasm_binary import const, local_get
from crank_lang.backends.direct_wasm.wasm_tidy import tidy

I32_LOAD, I64_LOAD, LOAD8_S, LOAD8_U, LOAD16_U = b"\x28\x02\x00", b"\x29\x03\x00", b"\x2c\x00\x00", b"\x2d\x00\x00", b"\x2f\x01\x00"
I64_LOAD8_U, I64_LOAD16_U, I64_LOAD32_U = b"\x31\x00\x00", b"\x33\x01\x00", b"\x35\x02\x00"
I32_AND, I64_AND, EXTEND_S, EXTEND_U, I32_EQZ, I64_EQZ = b"\x71", b"\x83", b"\xac", b"\xad", b"\x45", b"\x50"
# i64 eq, lt_s, gt_s, le_s and ge_s with the i32 test that replaces each.
NARROWED = {b"\x51": b"\x46", b"\x53": b"\x49", b"\x55": b"\x4b", b"\x57": b"\x4d", b"\x59": b"\x4f"}
COMPARE = {b"\x51": lambda a, b: a == b, b"\x53": lambda a, b: a < b, b"\x55": lambda a, b: a > b,
           b"\x57": lambda a, b: a <= b, b"\x59": lambda a, b: a >= b}


def clean(code):
    return tidy(code, 2, 1, (), lambda index: (0, 0))[0]


class RedundantMaskTests(unittest.TestCase):
    def test_a_mask_that_keeps_every_loaded_bit_goes_and_the_load_stays(self):
        for load, mask_type, bit_and, masks in (
                (LOAD8_U, "i32", I32_AND, (255, 511, 0xffff, -1)),
                (LOAD16_U, "i32", I32_AND, (0xffff, 0x1ffff, -1)),
                (I64_LOAD8_U, "i64", I64_AND, (255, 0xffff, -1)),
                (I64_LOAD16_U, "i64", I64_AND, (0xffff, 0xffffffff, -1)),
                (I64_LOAD32_U, "i64", I64_AND, (0xffffffff, -1))):
            for mask in masks:
                with self.subTest(load=load, mask=mask):
                    code = local_get(0) + load + const(mask, mask_type) + bit_and
                    self.assertEqual(clean(code), local_get(0) + load)

    def test_a_mask_that_clears_a_loaded_bit_or_follows_another_value_stays(self):
        for code in (local_get(0) + LOAD8_U + const(127, "i32") + I32_AND,
                     local_get(0) + LOAD8_U + const(254, "i32") + I32_AND,
                     local_get(0) + LOAD16_U + const(255, "i32") + I32_AND,
                     local_get(0) + LOAD8_S + const(255, "i32") + I32_AND,
                     local_get(0) + I32_LOAD + const(255, "i32") + I32_AND,
                     local_get(0) + const(255, "i32") + I32_AND,
                     local_get(0) + I64_LOAD32_U + const(0xffff, "i64") + I64_AND,
                     local_get(0) + I64_LOAD16_U + const(255, "i64") + I64_AND,
                     local_get(0) + I64_LOAD + const(0xffffffff, "i64") + I64_AND):
            with self.subTest(code=code):
                self.assertEqual(clean(code), code)


class WidenedTestTests(unittest.TestCase):
    def test_equal_and_signed_tests_of_a_widened_u32_use_i32(self):
        for wide, narrow in NARROWED.items():
            for value in (0, 1, 10, 200, (1 << 31) - 1):
                if wide == b"\x51" and not value:
                    continue
                with self.subTest(wide=wide, value=value):
                    code = local_get(0) + EXTEND_U + const(value, "i64") + wide
                    folded = clean(code)
                    self.assertEqual(folded, local_get(0) + const(value, "i32") + narrow)
                    self.assertLess(len(folded), len(code))

    def test_a_widened_u32_equal_to_zero_is_one_i32_test(self):
        self.assertEqual(clean(local_get(0) + EXTEND_U + const(0, "i64") + b"\x51"), local_get(0) + I32_EQZ)
        # Without the widening the value is an i64 and keeps its own test.
        self.assertEqual(clean(local_get(0) + const(0, "i64") + b"\x51"), local_get(0) + I64_EQZ)

    def test_constants_outside_i32_sign_extension_and_plain_i64_stay(self):
        for wide in NARROWED:
            for code in (local_get(0) + EXTEND_U + const(-1, "i64") + wide,
                         local_get(0) + EXTEND_U + const(1 << 31, "i64") + wide,
                         local_get(0) + EXTEND_U + const(1 << 32, "i64") + wide,
                         local_get(0) + EXTEND_S + const(5, "i64") + wide,
                         local_get(0) + const(5, "i64") + wide):
                with self.subTest(code=code):
                    self.assertEqual(clean(code), code)

    def test_the_i32_test_agrees_with_the_i64_test_on_every_boundary(self):
        # Zero extension leaves 0..2**32-1 and the constant is 0..2**31-1, so
        # the signed i64 order of the two is the unsigned i32 order.
        edges = (0, 1, 2, 127, 255, (1 << 31) - 1, 1 << 31, (1 << 31) + 1, (1 << 32) - 1)
        for wide, test in COMPARE.items():
            for bits in edges:
                for value in (0, 1, 255, (1 << 31) - 1):
                    widened = bits  # i64.extend_i32_u of the u32 bit pattern.
                    self.assertEqual(test(widened, value), test(bits & 0xffffffff, value & 0xffffffff),
                                     (wide, bits, value))


if __name__ == "__main__":
    unittest.main()
