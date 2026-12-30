"""The table-driven decoder returns what the branch-by-branch decoder did.

_reference() is the decoder as it was before the fixed-row tables: every
well-formed, malformed and truncated input must give the same rows or the same
Unsupported message from both.
"""
import random
import unittest

from crank_lang.backends.direct_wasm import wasm_code
from crank_lang.backends.direct_wasm.wasm_code import (
    BLOCK, BR_TABLE, IF, LOOP, Unsupported, _BARE, _BLOCKTYPES, _INDEXED, _leb, _vector)


def _reference(code, structural=False):
    result, position, size = [], 0, len(code)
    try:
        while position < size:
            start = position
            op = code[position]
            position += 1
            immediate = None
            if 0x45 <= op <= 0xc4 or op in _BARE:
                pass
            elif op in _INDEXED:
                immediate = code[position]
                if immediate < 0x80:
                    position += 1
                else:
                    immediate, position = _leb(code, position)
            elif 0x28 <= op <= 0x3e:
                flags = code[position]
                if flags < 0x80:
                    position += 1
                else:
                    flags, position = _leb(code, position)
                if flags & 0x40:
                    _, position = _leb(code, position)
                if code[position] < 0x80:
                    position += 1
                else:
                    _, position = _leb(code, position)
            elif op == 0x41 or op == 0x42:
                if code[position] < 0x80:
                    position += 1
                else:
                    _, position = _leb(code, position)
            elif op == BLOCK or op == LOOP or op == IF:
                if code[position] in _BLOCKTYPES:
                    immediate = code[position]
                    position += 1
                else:
                    _, position = _leb(code, position)
            elif op == 0x43:
                position += 4
            elif op == 0x44:
                position += 8
            elif op == 0x3f or op == 0x40:
                position += 1
            elif op == BR_TABLE:
                count, position = _leb(code, position)
                for _ in range(count + 1):
                    _, position = _leb(code, position)
            elif op == 0x11:
                _, position = _leb(code, position)
                _, position = _leb(code, position)
            elif op == 0x1c:
                count, position = _leb(code, position)
                position += count
            elif op == 0xfd and structural:
                op, position = _vector(code, position)
            elif op == 0xfe and structural:
                sub = code[position]
                if sub in (0x00, 0x01, 0x10, 0x17, 0x1e, 0x41, 0x48):
                    memarg = b'\x02\x00'
                elif sub in (0x11, 0x18, 0x1f, 0x42, 0x49):
                    memarg = b'\x03\x00'
                elif sub in (0x12, 0x19, 0x20, 0x43, 0x4a):
                    memarg = b'\x00\x00'
                elif sub in (0x13, 0x1a, 0x21, 0x44, 0x4b):
                    memarg = b'\x01\x00'
                else:
                    raise Unsupported('Unsupported worker atomic instruction')
                if code[position + 1:position + 3] != memarg:
                    raise Unsupported('Unsupported worker atomic instruction')
                op, position = 0xfe00 | sub, position + 3
            elif op == 0xfc:
                sub, position = _leb(code, position)
                op = 0xfc00 | sub
                if sub == 8:
                    _, position = _leb(code, position)
                    position += 1
                elif sub == 10:
                    position += 2
                elif sub == 11:
                    position += 1
                elif sub > 7:
                    raise Unsupported(f'Unsupported 0xfc instruction {sub}')
            else:
                raise Unsupported(f'Unsupported Wasm opcode 0x{op:02x}')
            result.append([op, immediate, code[start:position]])
    except IndexError:
        raise Unsupported('Truncated Wasm code') from None
    if position != size:
        raise Unsupported('Truncated Wasm code')
    return result


def _outcome(decoder, code, structural):
    try:
        return 'rows', decoder(code, structural)
    except Unsupported as error:
        return 'unsupported', str(error)


# A body that uses every kind of instruction the tables serve, the long forms
# beside them, and the instructions that stay on the ordinary path.
BODY = bytes((
    0x02, 0x40,                    # block
    0x03, 0x7f,                    # loop (result i32)
    0x20, 0x00, 0x20, 0x80, 0x01,  # local.get 0; local.get 128
    0x41, 0x08, 0x41, 0xc0, 0x00,  # i32.const 8; i32.const 64
    0x6a, 0x28, 0x02, 0x00,        # i32.add; i32.load
    0x42, 0x7f, 0x1a,              # i64.const -1; drop
    0x04, 0x00,                    # if (type 0)
    0x0c, 0x01, 0x05, 0x10, 0x07,  # br 1; else; call 7
    0x0b,                          # end
    0x21, 0x01, 0x20, 0x01,        # local.set 1; local.get 1
    0x0e, 0x01, 0x00, 0x01,        # br_table 0 1
    0x3f, 0x00, 0x1a,              # memory.size; drop
    0x43, 0x00, 0x00, 0x80, 0x3f,  # f32.const 1
    0x1a, 0xfc, 0x0a, 0x00, 0x00,  # drop; memory.copy
    0x0b, 0x0b, 0x0f))             # end; end; return


class DecodeMatchesReference(unittest.TestCase):
    def same(self, code, structural=False):
        expected = _outcome(_reference, code, structural)
        actual = _outcome(wasm_code._decode, code, structural)
        self.assertEqual(actual, expected, (code.hex(), structural))
        if actual[0] == 'rows':
            self.assertEqual(b''.join(row[2] for row in actual[1]), code)
            for row in actual[1]:
                self.assertIs(type(row), list)
                self.assertIs(type(row[2]), bytes)

    def test_every_input_of_up_to_two_bytes(self):
        self.same(b'')
        for first in range(256):
            self.same(bytes((first,)))
            self.same(bytes((first,)), structural=True)
            for second in range(256):
                self.same(bytes((first, second)))

    def test_table_opcodes_in_front_of_every_byte_and_a_tail(self):
        # Each table opcode, each immediate byte, then a valid, a continuing
        # and a missing tail: the short form, the LEB form and the truncation.
        tabled = [op for op in range(256) if wasm_code._TWO_BYTE_ROWS[op] is not None]
        self.assertEqual(len(tabled), 13)
        for op in tabled:
            for byte in range(256):
                for tail in (b'', b'\x00', b'\x7f', b'\x80', b'\x80\x01', b'\x0b', b'\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff'):
                    self.same(bytes((op, byte)) + tail)

    def test_every_truncation_and_single_byte_change_of_a_body(self):
        self.assertEqual(_outcome(wasm_code._decode, BODY, False)[0], 'rows')
        for end in range(len(BODY) + 1):
            self.same(BODY[:end])
            self.same(BODY[:end], structural=True)
        for at in range(len(BODY)):
            for value in (0x00, 0x0b, 0x20, 0x40, 0x41, 0x7f, 0x80, 0xfd, 0xfe, 0xff):
                self.same(BODY[:at] + bytes((value,)) + BODY[at + 1:])

    def test_random_inputs(self):
        chooser = random.Random(490)
        common = (0x02, 0x03, 0x04, 0x05, 0x0b, 0x0c, 0x0d, 0x0e, 0x10, 0x11, 0x1c, 0x20, 0x21, 0x22,
                  0x28, 0x36, 0x3f, 0x41, 0x42, 0x43, 0x44, 0x6a, 0x80, 0xfc, 0xfd, 0xfe)
        for _ in range(20000):
            code = bytes(chooser.choice(common) if chooser.random() < 0.6 else chooser.randrange(256)
                         for _ in range(chooser.randrange(1, 14)))
            self.same(code)
            self.same(code, structural=True)

    def test_decode_and_decode_structure_agree_with_reference(self):
        vector = BODY + b'\xfd\x0f'  # i8x16.splat: scalar decode declines
        self.assertEqual(wasm_code.decode(BODY), _reference(BODY))
        self.assertEqual(wasm_code.decode(bytearray(BODY)), _reference(BODY))
        self.assertEqual(wasm_code.decode_structure(vector), _reference(vector, True))
        with self.assertRaises(Unsupported):
            wasm_code.decode(vector)


class FixedRows(unittest.TestCase):
    def test_tables_are_fixed_in_size(self):
        self.assertEqual(len(wasm_code._ONE_BYTE_ROWS), 256)
        self.assertEqual(len(wasm_code._TWO_BYTE_ROWS), 256)
        for rows in wasm_code._TWO_BYTE_ROWS:
            if rows is not None:
                self.assertIs(type(rows), tuple)
                self.assertEqual(len(rows), 0x80)
        before = [id(rows) for rows in wasm_code._TWO_BYTE_ROWS]
        for _ in range(3):
            wasm_code._decode(BODY)
        self.assertEqual([id(rows) for rows in wasm_code._TWO_BYTE_ROWS], before)

    def test_each_row_decodes_from_its_own_bytes(self):
        for rows in (wasm_code._ONE_BYTE_ROWS, *filter(None, wasm_code._TWO_BYTE_ROWS)):
            for row in filter(None, rows):
                self.assertEqual(_reference(row[2]), [row])

    def test_decode_returns_a_new_list_each_call(self):
        first, second = wasm_code.decode(BODY), wasm_code.decode(BODY)
        self.assertIsNot(first, second)
        first[0] = None
        self.assertEqual(wasm_code.decode(BODY), second)

    def test_passes_leave_the_shared_rows_unchanged(self):
        bodies = (
            BODY,
            bytes.fromhex('21012001'),                          # tee_pairs
            bytes.fromhex('20002001' '48' '45' '0d00'),         # complement_tests
            bytes.fromhex('2000' '4108' '6a' '280200'),         # fold_offsets
            bytes.fromhex('2000410146' '047f4101' '05' '2000410246' '0b'),  # flatten_or
            bytes.fromhex('2000' '2102' '2002' '2002' '6a'),    # remove_local_copies
        )
        passes = (wasm_code.tee_pairs, wasm_code.remove_local_copies, wasm_code.fold_offsets,
                  wasm_code.forward_loads, wasm_code.flatten_or, wasm_code.mask_tests,
                  wasm_code.reuse_checked_byte_loads, wasm_code.drop_masked_range_checks,
                  wasm_code.thread_width_chains, wasm_code.branch_and_exits, wasm_code.complement_tests)
        changed = 0
        for body in bodies:
            for rewrite in passes:
                result = rewrite(body)
                changed += result != body
                # What a pass hands on still decodes to the rows it recorded.
                self.assertEqual(wasm_code.decode(result), _reference(bytes(result)))
        self.assertGreater(changed, 0)
        self.assertEqual(wasm_code._fixed_rows(), (wasm_code._ONE_BYTE_ROWS, wasm_code._TWO_BYTE_ROWS))


if __name__ == '__main__':
    unittest.main()
