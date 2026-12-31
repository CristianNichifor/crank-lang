"""Necessary byte signatures must preserve all decoded Wasm decisions."""
from itertools import product
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm import wasm_code as code, wasm_temps as temps
from crank_lang.backends.direct_wasm.wasm_cells import reuse_cells
from crank_lang.backends.shared.wasm_binary import (
    OP, const, local_get, local_set, local_tee, memory_op,
)
from test_wasm_rewrite_handoff import CHAINS, LOAD, checked_byte, TEE


class AllMarkers(bytes):
    """Force the cheap presence and repetition guards open, keeping the exact bytes."""

    def __contains__(self, value):
        return True

    def count(self, value):
        return 2


class GuardTests(unittest.TestCase):
    def setUp(self):
        code._DECODED.clear()
        self.addCleanup(code._DECODED.clear)

    def equivalent(self, rewrite, body, *, skip=False):
        code._DECODED.clear()
        expected = rewrite(AllMarkers(body))
        code._DECODED.clear()
        if skip:
            with patch.object(code, '_decode', side_effect=AssertionError('unexpected decode')):
                self.assertIs(rewrite(body), body)
            self.assertEqual(expected, body)
        else:
            result = rewrite(body)
            self.assertEqual(result, expected)
            if result != body:
                self.assertEqual(code.decode(result), code._decode(result))
            return result

    def test_single_markers_and_incomplete_patterns_do_not_walk_instructions(self):
        # Each candidate lacks one necessary marker. These byte patterns
        # can all occur inside ordinary data immediates.
        arm, end, start = code._WIDTH_ARM, code._WIDTH_END, code._WIDTH_STARTS[0]
        guard, access = code._CHECKED_BYTE_GUARD, code._CHECKED_BYTE_ACCESS
        for markers in ((arm, end, end, start), (arm, arm, end, start), (arm, arm, end, end),
                        (guard, guard, access), (guard, access, access)):
            body = b''.join(b'\x44' + marker.ljust(8, b'\x00') + OP['drop'] for marker in markers)
            rewrite = code.thread_width_chains if arm in markers else code.reuse_checked_byte_loads
            self.equivalent(rewrite, body, skip=True)
        self.equivalent(temps.join_temporaries, const(1, 'i32') + local_set(7), skip=True)
        self.equivalent(temps.join_temporaries, local_get(2) + OP['drop'], skip=True)
        self.equivalent(temps.float_offsets, local_get(0) + const(2, 'i32') + OP['i32.add'], skip=True)
        self.equivalent(temps.float_offsets, local_get(0) * 3 + OP['i32.add'] * 2, skip=True)

    def test_minimum_chains_accept_both_types_and_wide_slots(self):
        for kind1, kind2, slot in product((0x7f, 0x7e), (0x7f, 0x7e), (1, 128, 16384)):
            def chain(kind, source, result):
                ty = 'i32' if kind == 0x7f else 'i64'
                return (bytes((code.BLOCK, kind)) + source + const(128, 'i32') + code._WIDTH_ARM
                        + const(1, ty) + b'\x0c\x01\x0b' + const(2, ty) + b'\x0c\x00\x0b' + local_set(result))

            pair = (chain(kind1, local_get(slot), slot + 1)
                    + chain(kind2, local_get(slot) + local_tee(slot + 2), slot + 3))
            self.assertNotEqual(self.equivalent(code.thread_width_chains, pair), pair)

    def test_cut_points_and_branch_boundaries_match_the_unguarded_passes(self):
        load = checked_byte(0, 2, 1, 3, TEE)
        for rewrite, body in ((code.thread_width_chains, CHAINS), (code.reuse_checked_byte_loads, LOAD),
                              (code.reuse_checked_byte_loads, load + OP['drop'] + load)):
            for cut in range(1, len(body)):
                self.equivalent(rewrite, body[:cut])
                self.equivalent(rewrite, body[:cut] + b'\x02\x40\x0b' + body[cut:])
            self.equivalent(rewrite, body + b'\xfd\x0c' + bytes(16))

    def test_joins_match_for_short_local_sequences(self):
        for parts in product((local_get(1), local_set(2), local_tee(2), const(3, 'i32'), OP['drop']), repeat=3):
            self.equivalent(temps.join_temporaries, b''.join(parts))

    def test_float_offsets_follow_the_edited_prefix_across_loads_and_stores(self):
        add, base, index = OP['i32.add'], local_get(128), local_get(129)
        for name, value in (('i32.load', b''), ('i32.store', local_get(1) + local_get(2) + add)):
            for amount in (7, 126, 128, 512):
                access = memory_op(name, offset=3)
                original = base + const(amount, 'i32') + add + index + add + value + access
                expected = base + index + add + value + memory_op(name, offset=3 + amount)
                ordinary = local_get(0) + memory_op('i32.load') + OP['drop']
                for prefix in (b'', ordinary, ordinary * 5):
                    body = prefix + original + ordinary + original
                    result = self.equivalent(temps.float_offsets, body)
                    self.assertEqual(result, prefix + expected + ordinary + expected)

    def test_reused_cells_hand_off_canonical_rows_without_fragment_decodes(self):
        read = local_get(0) + memory_op('i64.load') + OP['drop']
        write = local_get(0) + const(1, 'i64') + memory_op('i64.store')
        for first, slot in product((read, write), (1, 127, 128, 16384)):
            body = first + read + read
            code._DECODED.clear()
            with patch.object(code, '_decode', wraps=code._decode) as walk:
                result, added = reuse_cells(body, slot)
                decoded = code.decode(result)
            walk.assert_called_once_with(body)
            self.assertEqual(added, ('i64',))
            self.assertEqual(decoded, code._decode(result))
            self.assertIn(local_tee(slot), result)
            self.assertTrue(result.endswith((local_get(slot) + OP['drop']) * 2))
