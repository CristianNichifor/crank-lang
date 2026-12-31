"""The scalar Direct Wasm passes hand their rewritten instructions to the next pass."""
import unittest
from unittest import mock

from crank_lang.backends.direct_wasm import wasm_code
from crank_lang.backends.direct_wasm.wasm_code import (
    _decode, _encode_s64, decode, drop_masked_range_checks, flatten_or, mask_tests,
    reuse_checked_byte_loads, thread_width_chains)

GET, SET, TEE = 0x20, 0x21, 0x22
DROP = b"\x1a"
# A two-byte local index in front of and behind each shape must be carried over as it is.
AROUND = b"\x20\xc8\x01" + DROP


def equal(local, value):
    return bytes([GET, local, 0x41, value, 0x46])


def checked_byte(cursor, index, descriptor, value, keep):
    return bytes([GET, cursor, TEE, index, GET, descriptor, 0x29, 3, 8, 0x5a, 0x04, 0x40, 0x00, 0x0b,
                  GET, descriptor, 0x28, 2, 0, GET, index, 0xa7, 0x6a, 0x2d, 0, 0, keep, value])


def repeated_load(base):
    """(two loads of the same checked byte, the second replaced by a read) on locals from base."""
    first = (b"\x02\x7f" + checked_byte(base, base + 2, base + 1, base + 3, TEE) + b"\x0c\x00\x0b"
             + bytes([SET, base + 4]))
    return (first + checked_byte(base, base + 5, base + 1, base + 6, SET),
            first + bytes([GET, base + 3, SET, base + 6]))


def compare(kind, local, limit):
    return bytes([kind, local, 0x41, limit, 0x49, 0x04, 0x40])


CHAINS = (b"\x02\x7f" + compare(GET, 0, 0x10) + b"\x41\x01\x0c\x01\x0b" + compare(GET, 0, 0x20)
          + b"\x41\x02\x0c\x01\x0b" + b"\x41\x03\x0c\x00\x0b" + bytes([SET, 2])
          + b"\x02\x7e" + bytes([GET, 0]) + compare(TEE, 1, 0x10) + b"\x42\x01\x0c\x01\x0b" + compare(GET, 1, 0x20)
          + b"\x42\x02\x0c\x01\x0b" + b"\x42\x03\x0c\x00\x0b" + bytes([SET, 3]))


def one_chain(alias):
    """CHAINS folded; alias is the copy of local 0 to local 1 made when local 1 is read later."""
    return (compare(GET, 0, 0x10) + b"\x41\x01\x21\x02" + alias + b"\x42\x01\x21\x03\x05"
            + compare(GET, 0, 0x20) + b"\x41\x02\x21\x02" + alias + b"\x42\x02\x21\x03\x05"
            + b"\x41\x03\x21\x02" + alias + b"\x42\x03\x21\x03\x0b\x0b")


ALIAS = bytes([GET, 0, SET, 1])
READ_ALIAS = bytes([GET, 1]) + DROP
OR = equal(0, 32) + b"\x04\x7f\x41\x01\x05" + equal(0, 10) + b"\x0b"
OR_FLAT = equal(0, 32) + equal(0, 10) + b"\x72"
MASK = equal(0, 32) + equal(0, 10) + b"\x72" + equal(0, 9) + b"\x72"
MASK_TEST = (bytes([GET, 0]) + b"\x41\xc0\x00\x49\x42" + _encode_s64(1 << 32 | 1 << 10 | 1 << 9)
             + bytes([GET, 0]) + b"\xad\x88\xa7\x71")
MASKED = bytes([GET, 0, 0x41, 30, 0x71, SET, 1, SET, 4])
GUARDED = MASKED + bytes([GET, 1, 0x41, 32, 0x4f, 0x04, 0x40, 0x00, 0x0b])
LOAD, REUSED = repeated_load(0)
LOAD_2, REUSED_2 = repeated_load(10)

# pass, code, the bytes it must give
CASES = (
    (flatten_or, OR, OR_FLAT),
    (flatten_or, OR + DROP + OR, OR_FLAT + DROP + OR_FLAT),
    # The or a rewrite leaves is itself a comparison for the next if.
    (flatten_or, OR + b"\x04\x7f\x41\x01\x05" + equal(0, 9) + b"\x0b", OR_FLAT + equal(0, 9) + b"\x72"),
    (mask_tests, MASK, MASK_TEST),
    (mask_tests, MASK + DROP + MASK, MASK_TEST + DROP + MASK_TEST),
    (drop_masked_range_checks, GUARDED, MASKED),
    (drop_masked_range_checks, GUARDED + AROUND + GUARDED, MASKED + AROUND + MASKED),
    (reuse_checked_byte_loads, LOAD, REUSED),
    (reuse_checked_byte_loads, LOAD + LOAD_2, REUSED + REUSED_2),
    (thread_width_chains, CHAINS, one_chain(b"")),
    (thread_width_chains, CHAINS + READ_ALIAS, one_chain(ALIAS) + READ_ALIAS),
    # Local 1 is read by both second chains, so each keeps it.
    (thread_width_chains, CHAINS + CHAINS, one_chain(ALIAS) * 2),
)


class DecodeHandoffTests(unittest.TestCase):
    def setUp(self):
        wasm_code._DECODED.clear()
        self.addCleanup(wasm_code._DECODED.clear)

    def test_rewrites_keep_their_bytes_and_hand_on_canonical_rows(self):
        for number, (rewrite, code, expected) in enumerate(CASES):
            for around in (b"", AROUND):
                with self.subTest(rewrite.__name__, number=number, around=bool(around)):
                    wasm_code._DECODED.clear()
                    given = around + code + around
                    result = rewrite(given)
                    self.assertIs(type(result), bytes)
                    self.assertEqual(result.hex(), (around + expected + around).hex())
                    self.assertEqual(list(wasm_code._DECODED[result]), _decode(result))
                    # The rows are shared with the code they came from, which must not change.
                    self.assertEqual(list(wasm_code._DECODED[given]), _decode(given))

    def test_the_next_reader_decodes_nothing(self):
        for number, (rewrite, code, _) in enumerate(CASES):
            with self.subTest(rewrite.__name__, number=number):
                wasm_code._DECODED.clear()
                with mock.patch.object(wasm_code, "_decode", wraps=_decode) as decoder:
                    decode(rewrite(code))
                self.assertEqual(decoder.call_count, 1)

    def test_a_shape_inside_a_constant_returns_the_same_object(self):
        # Put every required byte sequence in an immediate so all guards
        # succeed, yet no instruction in the body can be rewritten.
        for rewrite, guards in (
            (flatten_or, [wasm_code._OR_SHAPE]),
            (mask_tests, [wasm_code._EQ_THEN_OR]),
            (drop_masked_range_checks, [wasm_code._MASKED_SET[0]]),
            (reuse_checked_byte_loads, [wasm_code._CHECKED_BYTE_GUARD, wasm_code._CHECKED_BYTE_ACCESS] * 2),
            (thread_width_chains, [wasm_code._WIDTH_ARM, wasm_code._WIDTH_END, wasm_code._WIDTH_STARTS[0]] * 2),
        ):
            with self.subTest(rewrite.__name__):
                wasm_code._DECODED.clear()
                code = b"".join(b"\x44" + guard.ljust(8, b"\x00") + DROP for guard in guards)
                self.assertIs(rewrite(code), code)
                self.assertEqual(list(wasm_code._DECODED), [code])


if __name__ == "__main__":
    unittest.main()
