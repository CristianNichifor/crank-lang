"""Small instruction fixtures for wrapping induction products."""
import unittest

from crank_lang.backends.direct_wasm.wasm_code import decode
from crank_lang.backends.direct_wasm.wasm_induction import reduce_products
from crank_lang.backends.direct_wasm.wasm_tidy import tidy
from crank_lang.backends.shared.wasm_binary import const, local_get, local_set, local_tee


def initial(value, slot, kind='i64'):
    return const(value, kind) + local_set(slot)


# Counter 0, upper bound 1, multipliers 2 and 3, low word 4.
HEADER = initial(0, 0) + initial(-17, 2) + initial(13, 3, 'i32')
LOOP = b'\x02\x40\x03\x40' + local_get(0) + local_get(1) + b'\x59\x0d\x01'
GUARD = local_get(0) + const(0, 'i64') + b'\x53\x04\x40\x00\x0b'
PROJECT = local_get(0) + b'\xa7' + local_set(4)
WIDE = local_get(0) + local_get(2) + b'\x7e\x24\x00'
NARROW = local_get(4) + local_get(3) + b'\x6c\x24\x01'
NEXT = local_get(0) + const(1, 'i64') + b'\x7c' + local_set(0) + b'\x0c\x00\x0b\x0b'
BODY = HEADER + LOOP + GUARD + PROJECT + WIDE + NARROW + NEXT


def reduced(body):
    return b''.join(raw for _, _, raw in reduce_products(decode(body)))


class InductionProducts(unittest.TestCase):
    def test_running_sums_keep_guards_and_assignment_order(self):
        new = (initial(0, 0) + initial(17, 2) + initial(-13, 3, 'i32') + LOOP + GUARD
               + local_get(2) + const(-17, 'i64') + b'\x7c' + local_tee(2) + b'\x24\x00'
               + local_get(3) + const(13, 'i32') + b'\x6a' + local_tee(3) + b'\x24\x01' + NEXT)
        self.assertEqual(reduced(BODY), new)
        masked = local_get(0) + const(0xffffffff, 'i64') + b'\x83\xa7' + local_set(4)
        self.assertEqual(reduced(BODY.replace(PROJECT, masked)), new)
        # Reentry from an outer loop must also reset both sums.
        self.assertEqual(reduced(b'\x03\x40' + BODY + b'\x0c\x00\x0b'),
                         b'\x03\x40' + new + b'\x0c\x00\x0b')

    def test_forwarded_wrap_only_pays_for_one_tee(self):
        inline = BODY.replace(PROJECT, b'').replace(local_get(4), local_get(0) + b'\xa7')
        changed = reduced(inline)
        self.assertIn(WIDE, changed)
        self.assertNotIn(b'\xa7', changed)
        self.assertEqual(len(decode(changed)), len(decode(inline)))
        self.assertIn(local_get(3) + const(13, 'i32') + b'\x6a' + local_tee(3), changed)

    def test_smallest_signed_stride_negates_modulo_width(self):
        for slot, kind, value in ((2, 'i64', -17), (3, 'i32', 13)):
            low = -(1 << (int(kind[1:]) - 1))
            same = initial(low, slot, kind)
            changed = reduced(BODY.replace(initial(value, slot, kind), same))
            self.assertIn(same, changed)
            self.assertIn(local_get(slot) + const(low, kind), changed)

    def test_only_single_use_private_locals_and_exact_low_word(self):
        for body in (BODY + local_get(3), BODY + local_get(4),
                     BODY.replace(PROJECT, PROJECT + initial(1, 3, 'i32')),
                     BODY.replace(PROJECT, PROJECT + initial(1, 4, 'i32')),
                     BODY.replace(PROJECT, local_get(0) + const(255, 'i64') + b'\x83\xa7' + local_set(4)),
                     BODY.replace(HEADER, initial(1, 0) + HEADER[len(initial(0, 0)):]),
                     BODY.replace(NEXT, NEXT.replace(b'\x42\x01', b'\x42\x02'))):
            self.assertEqual(reduced(body), body)

    def test_skip_conditional_products_counter_changes_and_extra_backedges(self):
        for extra in (initial(4, 0), local_get(0) + local_tee(0) + b'\x1a',
                      b'\x41\x00\x0d\x00', b'\x41\x00\x0e\x00\x00',
                      b'\x41\x00\x04\x40\x0c\x01\x0b', b'\x03\x40\x0b'):
            body = BODY.replace(WIDE, extra + WIDE)
            self.assertEqual(reduced(body), body)
        body = BODY.replace(NARROW, b'\x41\x01\x04\x40' + NARROW + b'\x0b')
        self.assertEqual(reduced(body), body)

    def test_tidy_drops_word_temporary_and_preserves_a_shared_multiplier(self):
        body = BODY + local_get(2) + b'\x24\x00'
        code, slots = tidy(body, 2, 0, ('i64', 'i32', 'i32'), lambda _: (0, 0))
        self.assertEqual(slots, ('i32', 'i64'))
        self.assertEqual([op for op, _, _ in decode(code) if op in (0x6c, 0x7e)], [0x7e])


class RotatedLoops(unittest.TestCase):
    # A private constant supplies the rotate distance. Keep a second
    # local for the low byte, used by a commutative operation.
    init = initial(0, 0) + initial(11, 2)
    byte = local_get(0) + const(255, 'i64') + b'\x83'
    update = byte + local_set(4) + local_get(5) + local_get(4) + b'\x85' + local_get(2) + b'\x89' + local_set(5)

    def test_first_test_preserves_zero_trips_and_tail_uses_exact_inverse(self):
        for ge, lt in ((b'\x59', b'\x53'), (b'\x5a', b'\x54')):
            with self.subTest(compare=ge):
                before = self.init + LOOP.replace(b'\x59', ge) + GUARD + self.update + NEXT
                after = (initial(0, 0) + b'\x02\x40' + local_get(0) + local_get(1) + ge + b'\x0d\x00\x03\x40'
                         + GUARD + self.byte + local_tee(4) + local_get(5) + b'\x85'
                         + const(11, 'i64') + b'\x89' + local_set(5)
                         + local_get(0) + const(1, 'i64') + b'\x7c' + local_tee(0) + local_get(1)
                         + lt + b'\x0d\x00\x0b\x0b')
                self.assertEqual(reduced(before), after)
                self.assertLess(len(after), len(before))

    def test_keep_noncommutative_order_and_recheck_reassigned_bound(self):
        step = self.update.replace(b'\x85', b'\x7d') + initial(0, 1)
        after = reduced(self.init + LOOP + step + NEXT)
        self.assertIn(local_set(4) + local_get(5) + local_get(4) + b'\x7d', after)
        self.assertIn(initial(0, 1), after)
        self.assertIn(local_tee(0) + local_get(1) + b'\x53\x0d\x00', after)

    def test_refuse_extra_operands_side_exits_and_nonadjacent_ends(self):
        # Unconditional br can discard operands. A fallthrough may not.
        before = self.init + LOOP + self.update
        for code in (before + const(7, 'i64') + NEXT,
                     before + b'\x41\x00\x0d\x00' + NEXT,
                     before + b'\x41\x00\x0d\x01' + NEXT,
                     before + NEXT[:-1] + initial(8, 4) + b'\x0b',
                     before.replace(b'\x59', b'\x55') + NEXT):
            self.assertEqual(reduced(code), code)

    def test_bare_trap_makes_a_zero_net_operand_count_insufficient(self):
        # The set consumes a polymorphic operand. The constant is left on
        # the stack until br discards it. A br_if fallthrough would be invalid.
        dead = b'\x00' + local_set(6) + const(3, 'i64')
        before = self.init + LOOP + dead + self.update + NEXT
        self.assertEqual(reduced(before), before)

    def test_shared_or_reassigned_distance_stays_in_a_local(self):
        for extra in (initial(23, 2), local_get(2) + local_set(6)):
            after = reduced(self.init + LOOP + self.update + extra + NEXT)
            self.assertIn(initial(11, 2), after)
            self.assertIn(local_get(2) + b'\x89', after)
            self.assertIn(LOOP, after)

    def test_strength_reduced_strides_stay_in_locals_after_rotation(self):
        wide = WIDE[:-2] + local_set(6)
        narrow = NARROW[:-2] + local_set(7)
        # 2 and 3 supply products, 8 supplies the independent rotate count.
        step = self.update.replace(local_get(2), local_get(8))
        step = step.replace(local_set(4), local_set(9)).replace(local_get(4), local_get(9))
        before = HEADER + initial(11, 8) + LOOP + PROJECT + wide + narrow + step + NEXT
        after = reduced(before)
        self.assertIn(local_tee(2) + local_set(6), after)
        self.assertIn(local_tee(3) + local_set(7), after)
        self.assertIn(const(11, 'i64') + b'\x89', after)
        self.assertIn(local_tee(0) + local_get(1), after)
