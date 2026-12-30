"""Passes that borrow decoded Wasm rows emit the bytes private copies gave."""
import copy
import unittest
from unittest import mock

from crank_lang.backends.direct_wasm import wasm_code, wasm_tidy

GET0, GET1, GET2 = b'\x20\x00', b'\x20\x01', b'\x20\x02'
IF_I32, OTHERWISE, EQZ = b'\x04\x7f', b'\x05\x41\x00\x0b', b'\x45'


def loop(body):
    """block; loop; body; br_if 1; br 0; end; end"""
    return b'\x02\x40\x03\x40' + body + b'\x0d\x01\x0c\x00\x0b\x0b'


ONE = loop(GET0 + IF_I32 + GET1 + OTHERWISE + EQZ)
ONE_OUT = loop(GET0 + EQZ + b'\x0d\x01' + GET1 + EQZ)
# a and b and c: the last term is rewritten first, then the one in front.
CHAIN = loop(GET0 + IF_I32 + GET1 + OTHERWISE + IF_I32 + GET2 + OTHERWISE + EQZ)
CHAIN_OUT = loop(GET0 + EQZ + b'\x0d\x01' + GET1 + EQZ + b'\x0d\x01' + GET2 + EQZ)
# The bytes branch_and_exits() looks for, with a branch to the if itself.
DECLINED = loop(GET0 + IF_I32 + GET1 + GET1 + b'\x0d\x00' + OTHERWISE + EQZ)


class BorrowedInstructions(unittest.TestCase):
    def setUp(self):
        wasm_code._DECODED.clear()
        self.addCleanup(wasm_code._DECODED.clear)

    def check(self, run, code):
        """run(code) with borrowed rows, after checking it against private
        rows and that the cached rows of code did not change."""
        def private(given):
            return copy.deepcopy(wasm_code._decode(bytes(given)))

        with mock.patch.object(wasm_code, '_instructions', private), \
                mock.patch.object(wasm_tidy, '_instructions', private):
            expected = run(code)
        wasm_code._DECODED.clear()
        view = wasm_code._instructions(code)
        with mock.patch.object(wasm_code, 'decode', side_effect=AssertionError('unexpected copy')):
            result = run(code)
        self.assertEqual(result, expected)
        self.assertIsInstance(view, tuple)
        self.assertEqual(list(view), wasm_code._decode(code))
        return result

    def test_exit_rewrites_keep_their_bytes_and_hand_off_exact_rows(self):
        for code, expected in ((ONE, ONE_OUT), (CHAIN, CHAIN_OUT)):
            with self.subTest(code=code.hex()):
                result = self.check(wasm_code.branch_and_exits, code)
                self.assertEqual(result, expected)
                self.assertEqual(list(wasm_code._DECODED[result]), wasm_code._decode(result))

    def test_declined_exits_return_the_same_code(self):
        self.assertIn(b'\x05\x41\x00\x0b\x45\x0d', DECLINED)
        self.assertIs(self.check(wasm_code.branch_and_exits, DECLINED), DECLINED)
        self.assertEqual(list(wasm_code._DECODED), [DECLINED])

    def test_tidy_keeps_its_bytes_and_the_cached_rows(self):
        def run(code):
            return wasm_tidy.tidy(code, 1, 0, ('i32', 'i32', 'i64'), lambda index: (0, 0))

        for code in (ONE, ONE_OUT, CHAIN, CHAIN_OUT, DECLINED,
                     # An exit hides the store of an otherwise unused local.
                     b'\x0f\x41\x01\x21\x02',
                     b'\x20\x00\x22\x01\x21\x02\x20\x01\x20\x02\x6a\x1a'):
            with self.subTest(code=code.hex()):
                self.check(run, code)
        self.assertEqual(run(b'\x0f\x41\x01\x21\x02')[1], ())

    def test_unsupported_code_is_returned_unchanged(self):
        code = ONE + b'\xfd\x0c' + bytes(16)
        locals_ = ('i32', 'i32')
        self.assertIs(wasm_code.branch_and_exits(code), code)
        result = wasm_tidy.tidy(code, 1, 0, locals_, lambda index: (0, 0))
        self.assertIs(result[0], code)
        self.assertIs(result[1], locals_)


if __name__ == '__main__':
    unittest.main()
