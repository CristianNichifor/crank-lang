import unittest
from unittest import mock

from crank_lang.backends.direct_wasm import direct_wasm, wasm_code, wasm_frame
from crank_lang.backends.shared.wasm_binary import LINE_MARK, LOCATION_MARK_BIT
from crank_lang.backends.shared.wasm_binary import OP, const, global_get, global_set, local_get, local_set, local_tee, memory_op, uleb
from crank_lang.backends.direct_wasm.wasm_frame import forward_frame_cells, merge_frames, promote_frame_cells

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


# A frame of 32 bytes in local 1 taken behind the guard the emitter writes.
TAKE = (global_get(0) + local_tee(0) + const(4104, "i32") + b"\x49" + OP["if"] + VOID + const(0, "i32")
        + const(0, "i32") + OP["call"] + uleb(0) + b"\x00" + OP["end"] + local_get(0) + const(32, "i32")
        + OP["i32.sub"] + local_tee(1) + global_set(0))
WRAP, KEEP_HIGH = b"\xa7", (b"\xad", const(-(1 << 32), "i64") + b"\x83\x84")


class PromoteFrameCells(unittest.TestCase):
    def test_whole_cells_become_locals_and_the_frame_is_not_taken(self):
        code = TAKE + store(8, 7, kind="i64") + load(8, kind="i64") + SINK + LEAVE
        self.assertEqual(promote_frame_cells(code, 5),
                         (const(7, "i64") + local_set(6) + local_get(6) + SINK, ("i64", "i64")))

    def test_half_cell_store_keeps_the_other_half(self):
        code = TAKE + store(0, 7) + load(0) + SINK + LEAVE
        kept = const(7, "i32") + KEEP_HIGH[0] + local_get(5) + KEEP_HIGH[1] + local_set(5)
        self.assertEqual(promote_frame_cells(code, 5), (kept + local_get(5) + WRAP + SINK, ("i64",)))

    def test_zeroed_cells_and_a_derived_local(self):
        zero = local_get(1) + const(8, "i32") + OP["i32.add"] + const(0, "i32") + const(16, "i32") + OP["memory.fill"] + b"\x00"
        derive = local_get(1) + const(16, "i32") + OP["i32.add"] + local_set(3)
        code = TAKE + zero + derive + load(0, base=3, kind="i64") + SINK + LEAVE
        kept = const(0, "i64") + local_set(6) + const(0, "i64") + local_set(7) + local_get(7) + SINK
        self.assertEqual(promote_frame_cells(code, 5), (kept, ("i64", "i64", "i64")))

    def test_unused_frame_goes_with_its_guard(self):
        self.assertEqual(promote_frame_cells(TAKE + const(1, "i32") + SINK + LEAVE, 5), (const(1, "i32") + SINK, ()))

    def test_frame_inside_a_block_is_promoted_alone(self):
        inner = OP["block"] + VOID + TAKE + store(0, 7, kind="i64") + LEAVE + OP["end"]
        after = OP["block"] + VOID + const(7, "i64") + local_set(5) + OP["end"]
        outer = local_get(2) + OP["call"] + uleb(0)
        self.assertEqual(promote_frame_cells(outer + inner + outer, 5), (outer + after + outer, ("i64",)))

    def test_store_address_below_a_call_needs_its_arity(self):
        test = local_get(2) + OP["call"] + uleb(3) + OP["if"] + VOID + store(8, 5) + OP["end"]
        code = TAKE + local_get(1) + test + load(8, kind="i64") + memory_op("i64.store") + LEAVE
        self.assertEqual(promote_frame_cells(code, 5), (code, ()))
        kept = (local_get(2) + OP["call"] + uleb(3) + OP["if"] + VOID + const(5, "i32") + KEEP_HIGH[0] + local_get(6)
                + KEEP_HIGH[1] + local_set(6) + OP["end"] + local_get(6) + local_set(5))
        self.assertEqual(promote_frame_cells(code, 5, lambda index: (1, 1)), (kept, ("i64", "i64")))
        self.assertEqual(promote_frame_cells(code, 5, lambda index: (0, 1)), (code, ()))

    def test_anything_but_a_cell_access_keeps_the_frame(self):
        uses = (local_get(1) + OP["call"] + uleb(0),
                local_get(3) + local_get(1) + memory_op("i32.store"),
                local_get(1) + local_tee(3) + SINK,
                local_get(1) + const(8, "i32") + OP["i32.add"] + SINK,
                local_get(1) + const(8, "i32") + OP["i32.add"] + const(7, "i32") + memory_op("i32.store"),
                store(4, 7),
                store(32, 7),
                store(0, 7, kind="i64") + local_get(1) + memory_op("i32.load8_u") + SINK,
                local_get(1) + const(1, "i32") + memory_op("i32.store8"),
                local_get(1) + const(1, "i32") + const(8, "i32") + OP["memory.fill"] + b"\x00",
                local_get(1) + const(0, "i32") + const(4, "i32") + OP["memory.fill"] + b"\x00",
                local_get(1) + local_get(3) + const(8, "i32") + OP["memory.copy"] + b"\x00\x00",
                local_get(0) + SINK)
        for use in uses:
            code = TAKE + use + LEAVE
            self.assertEqual(promote_frame_cells(code, 5), (code, ()))

    def test_use_the_frame_does_not_come_before_keeps_it(self):
        inner = OP["block"] + VOID + TAKE + store(0, 7, kind="i64") + LEAVE + OP["end"]
        code = inner + load(0, kind="i64") + SINK
        self.assertEqual(promote_frame_cells(code, 5), (code, ()))
        arms = local_get(2) + OP["if"] + VOID + TAKE + LEAVE + b"\x05" + load(0, kind="i64") + SINK + OP["end"]
        self.assertEqual(promote_frame_cells(arms, 5), (arms, ()))


FLOOR = 1024


def take(saved, root, size, below=0, floor=FLOOR, pointer=0):
    lower = const(below, "i32") + OP["i32.sub"] if below else b""
    return (global_get(pointer) + local_tee(saved) + const(floor + size + below, "i32") + b"\x49" + OP["if"] + VOID
            + const(0, "i32") + const(0, "i32") + OP["call"] + uleb(0) + b"\x00" + OP["end"] + local_get(saved)
            + const(size, "i32") + OP["i32.sub"] + local_tee(root) + lower + global_set(pointer))


def below(outer, distance, root):
    return local_get(outer) + const(distance, "i32") + OP["i32.sub"] + local_set(root)


class PromoteMixedFields(unittest.TestCase):
    # A packed tag prevents replacing the complete frame.
    tag = local_get(1) + const(1, "i32") + memory_op("i32.store8")

    def test_escaped_large_frame_never_scans_unrelated_stores(self):
        from unittest.mock import patch
        from crank_lang.backends.direct_wasm import wasm_frame

        escape = local_get(1) + const(8, "i32") + OP["i32.add"] + OP["call"] + uleb(0)
        code = take(0, 1, 320) + escape + (store(4, 2, base=2) + load(4, base=2) + SINK) * 16 + LEAVE
        with patch.object(wasm_frame, "_taken", wraps=wasm_frame._taken) as guard, \
                patch.object(wasm_frame, "_store_address", wraps=wasm_frame._store_address) as address:
            self.assertEqual(promote_frame_cells(code, 3), (code, ()))
        self.assertEqual(guard.call_count, 1)
        address.assert_not_called()

    def test_address_can_wait_for_a_zero_argument_call(self):
        call = OP["call"] + uleb(1)
        code = TAKE + self.tag + local_get(1) + call + memory_op("i32.store", offset=4) + load(4) + SINK + LEAVE
        kept = TAKE + self.tag + call + local_set(4) + local_get(4) + SINK + LEAVE
        self.assertEqual(promote_frame_cells(code, 4, lambda _: (0, 1)), (kept, ("i32",)))

    def test_promote_descriptor_alongside_tag_without_removing_guard(self):
        descriptor = (local_get(1) + local_get(2) + memory_op("i32.store", offset=4)
                      + local_get(1) + local_get(3) + memory_op("i64.store", offset=8))
        begin = OP["loop"] + VOID
        end = local_get(4) + OP["br_if"] + uleb(0) + OP["end"]
        reads = load(4) + SINK + load(8, kind="i64") + SINK
        code = TAKE + self.tag + descriptor + begin + reads + end + LEAVE
        kept = (TAKE + self.tag + local_get(2) + local_set(5) + local_get(3) + local_set(6)
                + begin + local_get(5) + SINK + local_get(6) + SINK + end + LEAVE)
        self.assertEqual(promote_frame_cells(code, 5), (kept, ("i32", "i64")))
        self.assertEqual(promote_frame_cells(code, 5, debug_frames=(1,)), (code, ()))

    def test_adjacent_words_updated_under_control_flow_use_distinct_locals(self):
        # Both words occupy one eight-byte cell in the whole-frame pass.
        choose = local_get(2) + OP["if"] + VOID
        assign = local_get(1) + load(0) + memory_op("i32.store", offset=4)
        code = (TAKE + store(0, 3) + store(4, 4) + choose + assign + OP["end"]
                + load(4) + SINK + LEAVE)
        kept = (TAKE + const(3, "i32") + local_set(3) + const(4, "i32") + local_set(4)
                + choose + local_get(3) + local_set(4) + OP["end"] + local_get(4) + SINK + LEAVE)
        self.assertEqual(promote_frame_cells(code, 3), (kept, ("i32", "i32")))

    def test_promote_only_the_disjoint_field_through_an_alias(self):
        derive = local_get(1) + const(8, "i32") + OP["i32.add"] + local_set(4)
        touches = (local_get(4) + memory_op("i32.load8_u", offset=3) + SINK,
                   local_get(4) + const(1, "i32") + memory_op("i32.store8", offset=3),
                   local_get(4) + memory_op("f32.load") + SINK,
                   load(7, kind="i64") + SINK,
                   local_get(4) + const(0, "i32") + const(8, "i32") + OP["memory.fill"] + b"\x00")
        for touch in touches:
            with self.subTest(touch=touch):
                prefix = TAKE + self.tag + derive + store(8, 3) + touch + load(8) + SINK
                code = prefix + store(16, 5) + load(8, base=4) + SINK + LEAVE
                kept = prefix + const(5, "i32") + local_set(5) + local_get(5) + SINK + LEAVE
                self.assertEqual(promote_frame_cells(code, 5), (kept, ("i32",)))

    def test_partial_promotion_requires_a_dominating_store(self):
        read = load(4) + SINK
        nested = local_get(1) + load(4) + memory_op("i32.store", offset=4)
        for body in (read + store(4, 2), nested + read,
                     local_get(2) + OP["if"] + VOID + store(4, 2) + OP["end"] + read,
                     local_get(2) + OP["if"] + VOID + store(4, 2) + b"\x05" + read + OP["end"]):
            code = TAKE + self.tag + body + LEAVE
            self.assertEqual(promote_frame_cells(code, 5), (code, ()))

    def test_large_frame_keeps_store_operand_traps_and_calls(self):
        frame = take(0, 1, 320)
        value = local_get(2) + local_get(3) + b"\x6e"  # i32.div_u can trap
        call = OP["call"] + uleb(0)
        code = frame + local_get(1) + value + memory_op("i32.store", offset=300) + call + load(300) + SINK + LEAVE
        kept = frame + value + local_set(4) + call + local_get(4) + SINK + LEAVE
        self.assertEqual(promote_frame_cells(code, 4), (kept, ("i32",)))

    def test_untracked_access_or_escape_preserves_every_store(self):
        derive = local_get(1) + const(8, "i32") + OP["i32.add"] + local_set(4)
        for use in (local_get(4) + OP["call"] + uleb(0),
                    local_get(3) + local_get(4) + memory_op("i32.store"),
                    local_get(4) + local_get(2) + OP["i32.add"] + memory_op("i32.load") + SINK,
                    load(30) + SINK, store(32, 0)):
            code = TAKE + self.tag + derive + store(4, 7) + use + load(4) + SINK + LEAVE
            self.assertEqual(promote_frame_cells(code, 5), (code, ()))


class PromoteComputedDescriptors(unittest.TestCase):
    # slot() places a slice after another value. Its two field accesses
    # carry their own displacement on top of the slot's address.
    slot = local_get(1) + const(8, "i32") + OP["i32.add"]

    def test_loop_uses_locals_for_both_descriptor_fields(self):
        init = (self.slot + local_get(2) + memory_op("i32.store")
                + self.slot + local_get(3) + memory_op("i64.store", offset=8))
        begin = OP["loop"] + VOID
        end = local_get(4) + OP["br_if"] + uleb(0) + OP["end"]
        reads = self.slot + memory_op("i32.load") + SINK + self.slot + memory_op("i64.load", offset=8) + SINK
        code = TAKE + init + begin + reads + end + LEAVE
        kept = (TAKE + local_get(2) + local_set(5) + local_get(3) + local_set(6)
                + begin + local_get(5) + SINK + local_get(6) + SINK + end + LEAVE)
        self.assertEqual(promote_frame_cells(code, 5), (kept, ("i32", "i64")))
        self.assertEqual(promote_frame_cells(code, 5, debug_frames=(1,)), (code, ()))

    def test_expanded_copy_keeps_source_loads_and_reads_low_pointer_word(self):
        from crank_lang.backends.direct_wasm.wasm_bulk import expand_small_bulk

        tag = local_get(1) + const(1, "i32") + memory_op("i32.store8")
        copy = self.slot + local_get(2) + const(16, "i32") + OP["memory.copy"] + b"\x00\x00"
        reads = load(8) + SINK + load(16, kind="i64") + SINK
        code, added = expand_small_bulk(TAKE + tag + copy + reads + LEAVE, 3)
        self.assertEqual(added, ())
        # Both potentially trapping source loads precede either assignment.
        kept = (TAKE + tag + load(0, base=2, kind="i64") + load(8, base=2, kind="i64")
                + local_set(3) + local_set(4) + local_get(4) + WRAP + SINK + local_get(3) + SINK + LEAVE)
        self.assertEqual(promote_frame_cells(code, 3), (kept, ("i64", "i64")))

    def test_low_word_requires_dominance_and_no_partial_writes(self):
        frame = take(0, 1, 320)
        read = load(8) + SINK
        write = store(8, 3, kind="i64")
        for body in (read + write, write + store(8, 4) + read, write + store(12, 4) + read,
                     local_get(2) + OP["if"] + VOID + write + OP["end"] + read):
            code = frame + body + LEAVE
            self.assertEqual(promote_frame_cells(code, 3), (code, ()))
        code = frame + write + read + LEAVE
        kept = frame + const(3, "i64") + local_set(3) + local_get(3) + WRAP + SINK + LEAVE
        self.assertEqual(promote_frame_cells(code, 3), (kept, ("i64",)))

    def test_nested_load_and_trapping_value_stay_in_order(self):
        value = self.slot + memory_op("i32.load") + local_get(2) + b"\x6e"  # i32.div_u
        code = TAKE + store(8, 3) + self.slot + value + memory_op("i32.store") + load(8) + SINK + LEAVE
        kept = (TAKE + const(3, "i32") + local_set(3) + local_get(3) + local_get(2) + b"\x6e"
                + local_set(3) + local_get(3) + SINK + LEAVE)
        self.assertEqual(promote_frame_cells(code, 3), (kept, ("i32",)))

    def test_overlapping_alias_keeps_only_the_affected_field_in_memory(self):
        alias = self.slot + local_set(3)
        touch = local_get(3) + const(1, "i32") + memory_op("i32.store8", offset=2)
        prefix = TAKE + alias + store(8, 2) + touch + self.slot + memory_op("i32.load") + SINK
        code = prefix + store(16, 5, kind="i64") + self.slot + memory_op("i64.load", offset=8) + SINK + LEAVE
        kept = prefix + const(5, "i64") + local_set(4) + local_get(4) + SINK + LEAVE
        self.assertEqual(promote_frame_cells(code, 4), (kept, ("i64",)))

    def test_escape_dynamic_offset_or_out_of_frame_access_blocks_promotion(self):
        for use in (self.slot + OP["call"] + uleb(0),
                    self.slot + local_get(2) + OP["i32.add"] + memory_op("i32.load") + SINK,
                    self.slot + memory_op("i64.load", offset=20) + SINK,
                    self.slot + const(1, "i32") + memory_op("i32.store", offset=24),
                    local_get(2) + self.slot + memory_op("i32.store")):
            with self.subTest(use=use):
                code = TAKE + store(8, 3) + use + self.slot + memory_op("i32.load") + SINK + LEAVE
                self.assertEqual(promote_frame_cells(code, 3, lambda _: (1, 0)), (code, ()))

    def test_call_arity_distinguishes_value_producer_from_escape(self):
        call = OP["call"] + uleb(5)
        code = TAKE + self.slot + call + memory_op("i32.store") + load(8) + SINK + LEAVE
        kept = TAKE + call + local_set(2) + local_get(2) + SINK + LEAVE
        self.assertEqual(promote_frame_cells(code, 2), (code, ()))
        self.assertEqual(promote_frame_cells(code, 2, lambda _: (0, 1)), (kept, ("i32",)))


class FrameHandoff(unittest.TestCase):
    def setUp(self):
        wasm_code._DECODED.clear()
        self.addCleanup(wasm_code._DECODED.clear)

    def test_frame_rewrites_keep_line_and_location_marks_with_one_decode(self):
        marks = const(LINE_MARK | 7, "i64") + SINK + const(LINE_MARK | LOCATION_MARK_BIT | 9, "i64") + SINK
        code = TAKE + store(4, 7) + marks + load(4) + SINK + LEAVE
        fresh = wasm_code._decode

        def verify(stage, body, added, **options):
            self.assertEqual(list(wasm_code._structure(body)), fresh(body), stage)

        def run(debug):
            wasm_code._DECODED.clear()
            return direct_wasm._rewritten(code, 2, lambda _: (2, 0), debug, verify=verify)

        kept = marks + const(7, "i32") + SINK
        for debug, expected in (((), kept), ((1,), TAKE + kept + LEAVE)):
            with self.subTest(debug=debug):
                with mock.patch.object(wasm_frame, "_remember", return_value=None):
                    self.assertEqual(run(debug), (expected, ()))
                with mock.patch.object(wasm_code, "_decode", wraps=fresh) as decoded:
                    self.assertEqual(run(debug), (expected, ()))
                decoded.assert_called_once_with(code)

    def test_promoted_and_merged_rows_are_exact_without_decoding_again(self):
        promote = TAKE + store(0, 7) + load(0) + SINK + LEAVE
        merge = take(0, 1, 32) + take(2, 3, 16) + local_get(2) + global_set(0) + LEAVE
        for code, rewrite in ((promote, lambda body: promote_frame_cells(body, 128)[0]),
                              (merge, merge_frames)):
            with self.subTest(code=code):
                wasm_code._DECODED.clear()
                borrowed = wasm_code._instructions(code)
                result = rewrite(code)
                self.assertNotEqual(result, code)
                self.assertEqual(list(borrowed), wasm_code._decode(code))
                expected = wasm_code._decode(result)
                with mock.patch.object(wasm_code, "_decode", side_effect=AssertionError("decoded again")):
                    self.assertEqual(wasm_code.decode(result), expected)


class MergeFrames(unittest.TestCase):
    def test_frame_taken_right_after_another_is_part_of_it(self):
        body = store(4, 7, base=3) + local_get(3) + OP["call"] + uleb(0)
        code = (take(0, 1, 32) + OP["block"] + VOID + take(2, 3, 16) + body + local_get(2) + global_set(0)
                + OP["br"] + uleb(0) + OP["end"] + LEAVE)
        merged = (take(0, 1, 32, below=16) + OP["block"] + VOID + below(1, 16, 3) + body + OP["br"] + uleb(0)
                  + OP["end"] + LEAVE)
        self.assertEqual(merge_frames(code), merged)

    def test_three_frames_become_one_with_one_guard(self):
        code = (take(0, 1, 64) + OP["block"] + I32 + take(2, 3, 64) + OP["block"] + VOID + take(4, 5, 48)
                + local_get(4) + global_set(0) + OP["end"] + local_get(2) + global_set(0) + const(1, "i32")
                + OP["end"] + SINK + LEAVE)
        merged = (take(0, 1, 64, below=112) + OP["block"] + I32 + below(1, 64, 3) + OP["block"] + VOID
                  + below(3, 48, 5) + OP["end"] + const(1, "i32") + OP["end"] + SINK + LEAVE)
        self.assertEqual(merge_frames(code), merged)

    def test_frames_that_do_not_follow_each_other_are_kept(self):
        inner = take(2, 3, 16) + local_get(2) + global_set(0)
        between = (OP["call"] + uleb(0), local_get(6) + OP["if"] + VOID, OP["loop"] + VOID,
                   OP["block"] + VOID + OP["end"] + OP["block"] + VOID)
        for other in between:
            code = take(0, 1, 32) + other + inner + OP["end"] + LEAVE
            self.assertEqual(merge_frames(code), code)

    def test_unproven_frames_are_kept(self):
        give_back = local_get(2) + global_set(0)
        codes = (take(0, 1, 32) + take(2, 3, 16, floor=FLOOR + 8) + give_back + LEAVE,
                 take(0, 1, 32) + take(2, 3, 16, pointer=1) + local_get(2) + global_set(1) + LEAVE,
                 take(0, 1, 32) + take(2, 3, 16) + local_get(2) + SINK + give_back + LEAVE,
                 take(0, 1, 32) + take(2, 3, 16) + give_back + local_get(6) + local_set(3) + LEAVE,
                 take(0, 1, 32) + take(2, 3, 16) + give_back + local_get(6) + local_set(1) + LEAVE,
                 take(0, 1, 32) + take(0, 3, 16) + LEAVE,
                 take(2, 3, 16) + give_back,
                 OP["block"] + VOID + take(2, 3, 16) + give_back + OP["end"])
        for code in codes:
            self.assertEqual(merge_frames(code), code)


if __name__ == "__main__":
    unittest.main()
