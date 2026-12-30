"""Induction products in loops that leave early, as a search or a sort does."""
import unittest

from crank_lang.backends.direct_wasm.wasm_code import decode
from crank_lang.backends.direct_wasm.wasm_induction import reduce_products
from crank_lang.backends.shared.wasm_binary import const, local_get, local_set, local_tee


def initial(value, slot, kind='i64'):
    return const(value, kind) + local_set(slot)


# Counter 0, upper bound 1, multipliers 2 and 3, low word 4, arm multiplier 5.
HEADER = initial(0, 0) + initial(-17, 2) + initial(13, 3, 'i32')
LOOP = b'\x02\x40\x03\x40' + local_get(0) + local_get(1) + b'\x59\x0d\x01'
GUARD = local_get(0) + const(0, 'i64') + b'\x53\x04\x40\x00\x0b'
PROJECT = local_get(0) + b'\xa7' + local_set(4)
WIDE = local_get(0) + local_get(2) + b'\x7e\x24\x00'
NARROW = local_get(4) + local_get(3) + b'\x6c\x24\x01'
NEXT = local_get(0) + const(1, 'i64') + b'\x7c' + local_set(0) + b'\x0c\x00\x0b\x0b'
BODY = HEADER + LOOP + GUARD + PROJECT + WIDE + NARROW + NEXT
REDUCED = (initial(0, 0) + initial(17, 2) + initial(-13, 3, 'i32') + LOOP + GUARD
           + local_get(2) + const(-17, 'i64') + b'\x7c' + local_tee(2) + b'\x24\x00'
           + local_get(3) + const(13, 'i32') + b'\x6a' + local_tee(3) + b'\x24\x01' + NEXT)

FOUND = local_get(0) + const(7, 'i64') + b'\x51\x04\x40'  # if i == 7
STORE = local_get(0) + b'\x24\x02'
RETURNS = FOUND + STORE + b'\x0f\x0b'      # split-once: return at the separator
BREAKS = FOUND + STORE + b'\x0c\x02\x0b'   # sort: leave the block around the loop
OUTER = FOUND + b'\x0c\x03\x0b'            # leave an enclosing region as well


def reduced(body):
    return b''.join(raw for _, _, raw in reduce_products(decode(body)))


class EarlyExitInduction(unittest.TestCase):
    def test_exit_arm_before_the_products_keeps_running_sums(self):
        for arm in (RETURNS, BREAKS, OUTER):
            with self.subTest(arm=arm):
                self.assertEqual(reduced(BODY.replace(GUARD, GUARD + arm)),
                                 REDUCED.replace(GUARD, GUARD + arm))

    def test_exit_arm_between_and_after_the_products(self):
        between = reduced(BODY.replace(NARROW, RETURNS + NARROW))
        self.assertIn(RETURNS + local_get(3) + const(13, 'i32') + b'\x6a' + local_tee(3), between)
        self.assertIn(local_tee(2) + b'\x24\x00', between)
        self.assertNotIn(b'\xa7', between)
        after = reduced(BODY.replace(NEXT, BREAKS + NEXT))
        self.assertEqual(after, REDUCED.replace(NEXT, BREAKS + NEXT))

    def test_zero_trip_exit_and_guard_stay_ahead_of_the_first_sum(self):
        changed = reduced(BODY.replace(GUARD, GUARD + RETURNS))
        first = changed.index(local_tee(2))
        self.assertLess(changed.index(b'\x59\x0d\x01'), first)
        self.assertLess(changed.index(GUARD), first)
        self.assertLess(changed.index(RETURNS), first)
        # The sums start one stride behind, so the first use sees zero.
        self.assertIn(initial(17, 2) + initial(-13, 3, 'i32'), changed)

    def test_product_inside_an_exit_arm_stays_a_product(self):
        own = local_get(0) + b'\xa7' + local_get(5) + b'\x6c\x24\x02'
        arm = FOUND + own + b'\x0f\x0b'
        body = (HEADER + initial(5, 5, 'i32') + BODY[len(HEADER):]).replace(GUARD, GUARD + arm)
        changed = reduced(body)
        self.assertIn(arm, changed)
        self.assertIn(initial(5, 5, 'i32'), changed)
        self.assertIn(local_get(3) + const(13, 'i32') + b'\x6a' + local_tee(3), changed)
        # A multiplier the arm also reads is not private to the loop product.
        shared = FOUND + local_get(0) + b'\xa7' + local_get(3) + b'\x6c\x24\x02\x0f\x0b'
        body = BODY.replace(GUARD, GUARD + shared)
        self.assertEqual(reduced(body), body)

    def test_arms_that_can_reach_the_backedge_are_refused(self):
        for arm in (FOUND + STORE + b'\x0c\x00\x0b',             # leaves only the if
                    FOUND + STORE + b'\x0c\x01\x0b',             # continues the loop
                    FOUND + STORE + b'\x0b',                     # falls through
                    FOUND + b'\x0f\x05' + STORE + b'\x0b',       # else arm falls through
                    FOUND + b'\x0f\x01\x0b',                     # code behind the exit
                    FOUND + b'\x41\x00\x0d\x02' + b'\x0f\x0b',   # conditional branch inside
                    FOUND + b'\x41\x00\x04\x40\x0b\x0f\x0b',     # nested region
                    FOUND[:-1] + b'\x7e' + local_get(0) + b'\x0f\x0b' + b'\x1a'):  # typed if
            with self.subTest(arm=arm):
                body = BODY.replace(GUARD, GUARD + arm)
                self.assertEqual(reduced(body), body)

    def test_counter_rules_still_hold_beside_an_exit_arm(self):
        body = BODY.replace(GUARD, GUARD + RETURNS)
        for other in (body.replace(WIDE, initial(4, 0) + WIDE),
                      body.replace(NEXT, NEXT.replace(b'\x42\x01', b'\x42\x02')),
                      body.replace(HEADER, initial(1, 0) + HEADER[len(initial(0, 0)):]),
                      body + local_get(3)):
            with self.subTest(other=other):
                self.assertEqual(reduced(other), other)


if __name__ == '__main__':
    unittest.main()
