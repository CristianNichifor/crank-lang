import unittest

from crank_lang.backends.direct_wasm.wasm_code import flatten_or, forward_loads, mask_tests, tee_pairs

GET, SET, TEE = 0x20, 0x21, 0x22
IF_I32, ELSE, END, BR_IF = b"\x04\x7f", b"\x05", b"\x0b", b"\x0d\x00"
ONE, ZERO, EQ, OR, EQZ = b"\x41\x01", b"\x41\x00", b"\x46", b"\x72", b"\x45"
BYTE = b"\x2d\x00\x00"
ADDRESS = bytes([GET, 0, GET, 1]) + b"\xa7\x6a"


def equal(local, value):
    return bytes([GET, local, 0x41, value]) + EQ


def chain(*terms):
    code = terms[0]
    for term in terms[1:]:
        code += IF_I32 + ONE + ELSE + term + END
    return code


class FlattenOr(unittest.TestCase):
    def test_chain_of_comparisons_becomes_or(self):
        code = chain(equal(0, 32), equal(0, 10), equal(0, 9))
        self.assertEqual(flatten_or(code), equal(0, 32) + equal(0, 10) + OR + equal(0, 9) + OR)

    def test_arm_that_loads_stays_an_if(self):
        code = chain(equal(0, 32), ADDRESS + BYTE + b"\x41\x21\x49")
        self.assertEqual(flatten_or(code), code)

    def test_condition_that_is_not_a_comparison_stays_an_if(self):
        code = bytes([GET, 0]) + IF_I32 + ONE + ELSE + equal(0, 9) + END
        self.assertEqual(flatten_or(code), code)

    def test_arm_that_is_not_a_comparison_stays_an_if(self):
        code = equal(0, 32) + IF_I32 + ONE + ELSE + bytes([GET, 1]) + END
        self.assertEqual(flatten_or(code), code)


class MaskTests(unittest.TestCase):
    RANGE = b"\x41\xc0\x00\x49"
    MASK = b"\x42\x80\xcc\x80\x80\x10"
    TAIL = RANGE + MASK + bytes([GET, 0]) + b"\xad\x88\xa7\x71"

    def test_small_constants_become_a_bit_test(self):
        code = equal(0, 32) + equal(0, 10) + OR + equal(0, 9) + OR + equal(0, 13) + OR
        self.assertEqual(mask_tests(code), bytes([GET, 0]) + self.TAIL)

    def test_loaded_byte_feeds_the_range_test_without_a_reload(self):
        # log_summary.blank checks space, tab and carriage return.
        terms = equal(0, 32) + equal(0, 9) + OR + equal(0, 13) + OR
        expected = (ADDRESS + BYTE + bytes([TEE, 0]) + self.RANGE
                    + b"\x42\x80\xc4\x80\x80\x10" + bytes([GET, 0]) + b"\xad\x88\xa7\x71")
        direct = ADDRESS + BYTE + bytes([TEE, 0]) + terms[2:]
        stored = ADDRESS + BYTE + bytes([SET, 0]) + terms
        self.assertEqual(mask_tests(direct), expected)
        self.assertEqual(tee_pairs(mask_tests(stored)), expected)

    def test_mask_matches_equalities(self):
        mask = 1 << 32 | 1 << 10 | 1 << 9 | 1 << 13
        for value in range(256):
            self.assertEqual((mask >> (value % 64)) & (value < 64), int(value in (32, 10, 9, 13)))

    def test_bit_63_encodes_as_a_negative_constant(self):
        code = equal(0, 63) + equal(0, 1) + OR + equal(0, 0) + OR
        self.assertTrue(mask_tests(code).startswith(bytes([GET, 0]) + self.RANGE + b"\x42\x83\x80\x80\x80\x80\x80\x80\x80\x80\x7f"))

    def test_two_terms_large_constants_and_other_locals_stay(self):
        for code in (
            equal(0, 32) + equal(0, 10) + OR,
            equal(0, 32) + equal(0, 64) + OR + equal(0, 9) + OR,
            equal(0, 32) + equal(1, 10) + OR + equal(0, 9) + OR,
        ):
            self.assertEqual(mask_tests(code), code)


class ForwardByteLoads(unittest.TestCase):
    FIRST = ADDRESS + BYTE + bytes([TEE, 2])

    def test_guarded_load_is_reused_after_the_exit_branch(self):
        guard = bytes([GET, 3]) + IF_I32 + self.FIRST + ELSE + ZERO + END + EQZ + BR_IF
        self.assertEqual(forward_loads(guard + ADDRESS + BYTE), guard + bytes([GET, 2]))

    def test_load_is_not_reused_without_the_exit_branch(self):
        guard = bytes([GET, 3]) + IF_I32 + self.FIRST + ELSE + ZERO + END + b"\x1a"
        self.assertEqual(forward_loads(guard + ADDRESS + BYTE), guard + ADDRESS + BYTE)

    def test_load_is_not_reused_when_the_else_arm_is_not_zero(self):
        guard = bytes([GET, 3]) + IF_I32 + self.FIRST + ELSE + ONE + END + EQZ + BR_IF
        self.assertEqual(forward_loads(guard + ADDRESS + BYTE), guard + ADDRESS + BYTE)

    def test_load_is_not_reused_when_the_arm_branches(self):
        guard = bytes([GET, 3]) + IF_I32 + bytes([GET, 3]) + BR_IF + self.FIRST + ELSE + ZERO + END + EQZ + BR_IF
        self.assertEqual(forward_loads(guard + ADDRESS + BYTE), guard + ADDRESS + BYTE)

    def test_load_is_not_reused_after_an_index_write_store_or_call(self):
        for between in (b"\x41\x00" + bytes([SET, 1]), bytes([GET, 0]) + ZERO + b"\x3a\x00\x00", b"\x10\x00"):
            code = self.FIRST + b"\x1a" + between + ADDRESS + BYTE
            self.assertEqual(forward_loads(code), code)

    def test_straight_line_load_is_reused(self):
        code = self.FIRST + b"\x1a"
        self.assertEqual(forward_loads(code + ADDRESS + BYTE), code + bytes([GET, 2]))


if __name__ == "__main__":
    unittest.main()
