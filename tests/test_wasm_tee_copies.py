"""Coalescing must preserve every path through the original assignments."""
import unittest

from crank_lang.backends.direct_wasm.wasm_code import coalesce_tee_copies, decode
from crank_lang.backends.direct_wasm.wasm_tidy import tidy
from crank_lang.backends.shared.wasm_binary import OP, call, const, local_get, local_set, local_tee


def coalesce(code, params=0):
    before = decode(code)
    after = coalesce_tee_copies(before, params)
    result = b"".join(row[2] for row in after)
    # All instruction rows can be shared with the decoder cache.
    assert b"".join(row[2] for row in before) == code
    return result


class TeeCopyTests(unittest.TestCase):
    def test_radix_destination_guard_and_increment_share_the_loaded_cursor(self):
        # The sort scatter loop needs a copy for the bounds check and
        # address, then reads the same cursor to update the count.
        load = local_get(0) + OP["i64.load"] + b"\x00\x00"
        guard = (local_get(1) + OP["i64.ge_u"] + OP["if"] + b"\x40"
                 + OP["unreachable"] + OP["end"])
        update = local_get(2) + const(1, "i64") + OP["i64.add"]
        code = load + local_tee(2) + local_tee(3) + guard + local_get(3) + call(0) + update
        result, locals_ = tidy(code, 2, 1, ("i64", "i64"), lambda _: (1, 0))
        self.assertEqual(result, load + local_tee(2) + guard + local_get(2) + call(0) + update)
        self.assertEqual(locals_, ("i64",))

    def test_loop_may_skip_the_pair_and_read_either_initial_zero(self):
        loop = OP["loop"] + b"\x40" + local_get(1) + OP["if"] + b"\x40" + call(1)
        repeat = OP["end"] + local_get(0) + OP["br_if"] + b"\x00" + OP["end"]
        code = loop + local_tee(0) + local_set(1) + repeat + local_get(1)
        self.assertEqual(coalesce(code), loop.replace(local_get(1), local_get(0))
                         + local_set(0) + repeat + local_get(0))

    def test_chain_keeps_final_stack_effect_and_multi_byte_indices(self):
        prefix = call(0) + local_tee(130) + local_tee(2)
        reads = local_get(2) + local_get(1) + OP["i32.add"]
        for write in (local_set, local_tee):
            with self.subTest(write=write):
                self.assertEqual(coalesce(prefix + write(1) + reads),
                                 call(0) + write(130) + local_get(130) * 2 + OP["i32.add"])

    def test_parameters_are_not_zero_initialized(self):
        for first, last in ((0, 1), (1, 0)):
            code = local_get(1) + call(1) + call(2) + local_tee(first) + local_set(last) + local_get(0)
            self.assertEqual(coalesce(code, params=1), code)

    def test_another_write_before_or_after_invalidates_the_pair(self):
        pair = call(1) + local_tee(0) + local_set(1)
        for slot in (0, 1):
            other = call(2) + local_set(slot)
            for code in (other + pair, pair + other, pair + pair):
                self.assertEqual(coalesce(code), code)

    def test_no_alias_through_an_intervening_instruction(self):
        code = call(0) + local_tee(0) + OP["i32.eqz"] + local_set(1) + local_get(0)
        self.assertEqual(coalesce(code), code)
