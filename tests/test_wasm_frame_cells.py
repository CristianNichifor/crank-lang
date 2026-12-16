import unittest

from crank_lang.backends.direct_wasm.wasm_binary import OP, const, global_get, global_set, local_get, local_set, local_tee, memory_op, uleb
from crank_lang.backends.direct_wasm.wasm_frame import forward_frame_cells

VOID = b"\x40"
I32 = b"\x7f"
# Local 1 is the frame of 32 bytes, local 0 the stack pointer to restore.
FRAME = (global_get(0) + local_tee(0) + const(32, "i32") + OP["i32.sub"] + local_tee(1) + global_set(0))
LEAVE = local_get(0) + global_set(0)
SINK = OP["drop"]


def store(offset, value, base=1, kind="i32"):
    return local_get(base) + const(value, kind) + memory_op(kind + ".store", offset=offset)


def load(offset, base=1, kind="i32"):
    return local_get(base) + memory_op(kind + ".load", offset=offset)


class ForwardFrameCells(unittest.TestCase):
    def test_load_reads_the_stored_constant_and_the_store_goes(self):
        code = FRAME + store(4, 7) + load(4) + SINK + LEAVE
        self.assertEqual(forward_frame_cells(code), FRAME + const(7, "i32") + SINK + LEAVE)

    def test_call_and_other_stores_between_do_not_hide_the_cell(self):
        between = (OP["call"] + uleb(0) + local_get(3) + const(1, "i32") + memory_op("i32.store")
                   + local_get(3) + const(0, "i32") + const(8, "i32") + OP["memory.fill"] + b"\x00")
        code = FRAME + store(4, 7) + between + load(4) + SINK + LEAVE
        self.assertEqual(forward_frame_cells(code), FRAME + between + const(7, "i32") + SINK + LEAVE)

    def test_derived_local_names_the_same_cells(self):
        derive = local_get(1) + const(8, "i32") + OP["i32.add"] + local_set(4)
        code = FRAME + store(12, 5) + derive + load(4, base=4) + SINK + LEAVE
        self.assertEqual(forward_frame_cells(code), FRAME + const(5, "i32") + SINK + LEAVE)

    def test_frame_address_that_leaves_keeps_the_code(self):
        leaks = (local_get(1) + OP["call"] + uleb(0),
                 local_get(3) + local_get(1) + memory_op("i32.store"),
                 local_get(1) + local_set(3) + local_get(1) + local_set(3),
                 local_get(1) + const(0, "i32") + const(8, "i32") + OP["memory.fill"] + b"\x00",
                 local_get(1) + const(8, "i32") + OP["i32.add"] + OP["call"] + uleb(0))
        for leak in leaks:
            code = FRAME + store(4, 7) + leak + load(4) + SINK + LEAVE
            self.assertEqual(forward_frame_cells(code), code)

    def test_access_outside_the_frame_keeps_the_code(self):
        code = FRAME + store(32, 7) + load(32) + SINK + LEAVE
        self.assertEqual(forward_frame_cells(code), code)

    def test_function_without_a_frame_is_kept(self):
        code = store(4, 7) + load(4) + SINK
        self.assertEqual(forward_frame_cells(code), code)

    def test_overlapping_store_ends_the_constant(self):
        unknown = local_get(1) + local_get(3) + memory_op("i32.store", offset=4)
        narrow = local_get(1) + const(1, "i32") + memory_op("i32.store8", offset=6)
        wide = local_get(1) + const(1, "i64") + memory_op("i64.store", offset=0)
        for other in (unknown, narrow, wide):
            code = FRAME + store(4, 7) + other + load(4) + SINK + LEAVE
            self.assertEqual(forward_frame_cells(code), code)

    def test_other_width_is_not_forwarded(self):
        for read in (local_get(1) + memory_op("i32.load8_u", offset=4), load(0, kind="i64"), load(2)):
            code = FRAME + store(4, 7) + read + OP["drop"] + LEAVE
            self.assertEqual(forward_frame_cells(code), code)

    def test_store_in_one_arm_ends_the_constant_after_it(self):
        arm = local_get(3) + OP["if"] + VOID + store(4, 9) + OP["end"]
        code = FRAME + store(4, 7) + arm + load(4) + SINK + LEAVE
        self.assertEqual(forward_frame_cells(code), code)

    def test_constant_survives_a_block_that_leaves_the_cell(self):
        arm = local_get(3) + OP["if"] + VOID + store(8, 9) + load(8) + SINK + OP["br"] + uleb(0) + OP["end"]
        code = FRAME + store(4, 7) + arm + load(4) + SINK + LEAVE
        kept = local_get(3) + OP["if"] + VOID + const(9, "i32") + SINK + OP["br"] + uleb(0) + OP["end"]
        self.assertEqual(forward_frame_cells(code), FRAME + kept + const(7, "i32") + SINK + LEAVE)

    def test_constant_of_one_arm_does_not_reach_the_other(self):
        code = (FRAME + local_get(3) + OP["if"] + VOID + store(4, 7) + OP["else"] + load(4) + SINK
                + OP["end"] + LEAVE)
        self.assertEqual(forward_frame_cells(code), code)

    def test_loop_starts_without_constants(self):
        body = load(4) + SINK + store(4, 9) + local_get(3) + OP["br_if"] + uleb(0)
        code = FRAME + store(4, 7) + OP["loop"] + VOID + body + OP["end"] + LEAVE
        self.assertEqual(forward_frame_cells(code), code)

    def test_store_with_a_trapping_value_stays(self):
        value = local_get(3) + memory_op("i32.load")
        code = FRAME + local_get(1) + value + memory_op("i32.store", offset=4) + LEAVE
        self.assertEqual(forward_frame_cells(code), code)

    def test_frame_given_back_before_more_code_keeps_the_code(self):
        # A body expanded in place gives its frame back; later frames reuse the bytes.
        later = (local_get(3) + memory_op("i32.load") + SINK, OP["call"] + uleb(0), FRAME.replace(local_tee(1), local_tee(5)))
        for more in later:
            code = FRAME + store(4, 7) + load(4) + SINK + LEAVE + more + OP["return"]
            self.assertEqual(forward_frame_cells(code), code)

    def test_local_set_once_to_a_constant_is_read_as_it(self):
        code = (FRAME + const(1, "i32") + local_set(4) + local_get(4) + const(1, "i32") + OP["i32.eq"]
                + OP["if"] + VOID + store(4, 7) + OP["end"] + local_get(4) + const(2, "i32") + OP["i32.eq"]
                + OP["if"] + VOID + store(4, 8) + OP["end"] + load(4) + SINK + LEAVE)
        self.assertEqual(forward_frame_cells(code),
                         FRAME + OP["block"] + VOID + store(4, 7) + OP["end"] + load(4) + SINK + LEAVE)

    def test_local_set_twice_or_read_before_its_constant_is_kept(self):
        twice = const(1, "i32") + local_set(4) + const(2, "i32") + local_set(4) + local_get(4) + SINK
        early = local_get(4) + SINK + const(1, "i32") + local_set(4)
        arm = local_get(3) + OP["if"] + VOID + const(1, "i32") + local_set(4) + OP["end"] + local_get(4) + SINK
        for body in (twice, early, arm):
            code = FRAME + load(4) + SINK + body + LEAVE
            self.assertEqual(forward_frame_cells(code), code)

    def test_test_of_a_forwarded_constant_picks_the_arm(self):
        test = load(4) + const(1, "i32") + OP["i32.and"] + OP["i32.eqz"]
        fail = OP["if"] + VOID + const(-1, "i32") + OP["br"] + uleb(1) + OP["end"]
        for rights, result in ((1, const(3, "i32")), (2, const(-1, "i32") + OP["br"] + uleb(1) + const(3, "i32") + OP["br"] + uleb(0))):
            code = (FRAME + store(0, 3) + store(4, rights) + OP["block"] + I32 + test + fail + load(0)
                    + OP["br"] + uleb(0) + OP["end"] + SINK + LEAVE)
            expected = result if rights == 1 else OP["block"] + I32 + OP["block"] + VOID + result[:4] + OP["end"] + result[4:] + OP["end"]
            self.assertEqual(forward_frame_cells(code), FRAME + expected + SINK + LEAVE)

    def test_load_through_any_local_reads_the_constant_just_stored(self):
        kept = store(4, 0, base=3) + store(8, 9, base=3)
        code = FRAME + kept + load(4, base=3) + SINK + LEAVE
        self.assertEqual(forward_frame_cells(code), FRAME + kept + const(0, "i32") + SINK + LEAVE)

    def test_anything_that_may_write_between_keeps_the_load(self):
        between = (OP["call"] + uleb(0),
                   store(4, 1, base=5),
                   local_get(5) + local_set(3),
                   local_get(3) + local_get(5) + memory_op("i32.store", offset=4),
                   local_get(3) + const(1, "i32") + memory_op("i32.store8", offset=5),
                   local_get(5) + const(0, "i32") + const(8, "i32") + OP["memory.fill"] + b"\x00",
                   b"\x02" + VOID + b"\x0b")
        for other in between:
            code = FRAME + store(4, 0, base=3) + other + load(4, base=3) + SINK + LEAVE
            self.assertEqual(forward_frame_cells(code), code)

    def test_narrow_or_wider_load_of_the_stored_constant_is_kept(self):
        for kind, name in (("i32", "i32.load8_u"), ("i32", "i64.load"), ("i64", "i32.load")):
            code = (FRAME + store(0, 0, base=3, kind=kind) + local_get(3) + memory_op(name) + SINK + LEAVE)
            self.assertEqual(forward_frame_cells(code), code)

    def test_drop_check_of_a_slot_just_emptied_goes(self):
        empty = store(0, 0, base=3) + store(8, 0, base=3, kind="i64")
        check = (local_get(3) + memory_op("i32.load") + local_tee(4) + b"\x04" + VOID + local_get(4)
                 + OP["call"] + uleb(0) + b"\x0b")
        code = FRAME + empty + check + LEAVE
        self.assertEqual(forward_frame_cells(code), FRAME + empty + LEAVE)

    def test_drop_check_of_a_slot_that_may_be_full_stays(self):
        check = (local_get(3) + memory_op("i32.load") + local_tee(4) + b"\x04" + VOID + local_get(4)
                 + OP["call"] + uleb(0) + b"\x0b")
        code = FRAME + store(8, 0, base=3) + check + LEAVE
        self.assertEqual(forward_frame_cells(code), code)


if __name__ == "__main__":
    unittest.main()
