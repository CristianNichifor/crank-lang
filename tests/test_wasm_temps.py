"""Temporaries left by dropped checks go without moving an effect or a trap."""
import unittest

from crank_lang.backends.shared.wasm_binary import OP, call, const, local_get, local_set, local_tee, memory_op
from crank_lang.backends.direct_wasm.wasm_temps import float_offsets, forward_temporaries, narrow_extended_locals
import test_wasm_stack_operands as programs

BLOCK, LOOP, IF, END, TRAP = b"\x02\x40", b"\x03\x40", b"\x04\x40", b"\x0b", b"\x00"
GUARD = IF + TRAP + END
ADD, WRAP, WIDEN, WIDEN_S = OP["i32.add"], OP["i32.wrap_i64"], OP["i64.extend_i32_u"], OP["i64.extend_i32_s"]
LOAD, LOAD8, STORE = memory_op("i32.load"), memory_op("i32.load8_u"), memory_op("i32.store")
GLOBAL_SET = b"\x24\x01"


def br_if(depth):
    return b"\x0d" + bytes((depth,))


class ForwardTests(unittest.TestCase):
    def same(self, code):
        self.assertEqual(forward_temporaries(code), code)

    def test_a_value_moves_to_its_only_read(self):
        base = local_get(0) + const(88, "i32") + ADD
        index = local_get(1) + local_get(2) + WRAP + ADD + LOAD8
        self.assertEqual(forward_temporaries(base + local_set(3) + index + local_set(4) + local_get(3) + local_get(4)
                                             + ADD + LOAD8),
                         base + index + ADD + LOAD8)

    def test_a_second_read_or_write_keeps_the_local(self):
        value = local_get(0) + const(8, "i32") + ADD
        self.same(value + local_set(3) + local_get(3) + local_get(3) + ADD + call(1))
        self.same(value + local_set(3) + local_get(3) + call(1) + local_get(1) + local_set(3))
        # A tee leaves the value on the stack as well: it is read twice.
        self.same(value + local_tee(3) + call(1) + local_get(3) + call(1))

    def test_a_read_in_another_region_keeps_the_local(self):
        value = local_get(0) + const(8, "i32") + ADD + local_set(3)
        for between in (BLOCK, LOOP, local_get(1) + IF, END, local_get(1) + br_if(0), b"\x0f", b"\x0c\x00"):
            self.same(BLOCK + value + between + local_get(3) + call(1) + END + END)

    def test_a_write_of_an_operand_stops_the_move(self):
        value = local_get(0) + const(8, "i32") + ADD + local_set(3)
        self.same(value + local_get(1) + local_set(0) + local_get(3) + call(1))
        self.same(value + local_get(1) + local_tee(0) + call(1) + local_get(3) + call(1))
        # Another local may be written in between.
        self.assertEqual(forward_temporaries(value + local_get(1) + local_set(2) + local_get(3) + call(1)),
                         local_get(1) + local_set(2) + local_get(0) + const(8, "i32") + ADD + call(1))

    def test_a_load_does_not_pass_a_write_or_a_trap(self):
        value = local_get(0) + LOAD + local_set(3)
        store = local_get(1) + local_get(2) + STORE
        divide = local_get(1) + local_get(2) + OP["i32.div_u"] + local_set(2)
        guard = local_get(1) + GUARD
        fill = local_get(1) + local_get(1) + local_get(1) + b"\xfc\x0b\x00"
        for between in (store, call(1), local_get(1) + GLOBAL_SET, divide, guard, fill):
            self.same(value + between + local_get(3) + call(1))
        pure = local_get(1) + local_get(2) + ADD + local_set(2)
        self.assertEqual(forward_temporaries(value + pure + local_get(3) + call(1)),
                         pure + local_get(0) + LOAD + call(1))

    def test_a_value_of_locals_passes_a_call_a_store_and_a_trap_guard(self):
        value = local_get(0) + const(8, "i32") + ADD
        for between in (call(1), local_get(1) + local_get(2) + STORE, local_get(1) + GUARD):
            self.assertEqual(forward_temporaries(value + local_set(3) + between + local_get(3) + call(1)),
                             between + value + call(1))

    def test_a_value_that_can_trap_or_write_stays(self):
        for value in (local_get(0) + local_get(1) + OP["i32.div_s"], local_get(0) + OP["i64.trunc_f64_s"],
                      call(2), local_get(0) + local_tee(1)):
            self.same(value + local_set(3) + local_get(2) + local_get(3) + ADD + call(1))

    def test_held_values_come_back_in_the_order_of_their_writes(self):
        first = local_get(0) + const(8, "i32") + ADD + local_set(3)
        second = local_get(0) + const(9, "i32") + ADD + local_set(4)
        code = first + second + local_get(4) + call(1) + BLOCK + local_get(3) + call(1) + END
        self.assertEqual(forward_temporaries(code),
                         local_get(0) + const(9, "i32") + ADD + call(1) + first + BLOCK + local_get(3) + call(1) + END)

    def test_a_value_does_not_read_a_later_write_of_its_operand(self):
        # Local 4 is read by the value of local 3 before its own single write.
        code = (local_get(4) + const(1, "i32") + ADD + local_set(3) + local_get(0) + local_set(4)
                + local_get(3) + call(1))
        self.same(code)

    def test_undecodable_code_is_unchanged(self):
        code = local_get(0) + local_set(3) + b"\xfd\x0c" + bytes(16) + b"\x1a" + local_get(3) + call(1)
        self.same(code)


class NarrowTests(unittest.TestCase):
    def narrow(self, code, locals_=("i64", "i64")):
        return narrow_extended_locals(code, 2, tuple(locals_))

    def test_a_widened_value_read_only_to_be_wrapped_stays_i32(self):
        code = local_get(0) + LOAD8 + WIDEN + local_set(2) + local_get(1) + local_get(2) + WRAP + ADD + LOAD8
        self.assertEqual(self.narrow(code), (local_get(0) + LOAD8 + local_set(4) + local_get(1) + local_get(4) + ADD
                                             + LOAD8, ("i64", "i64", "i32")))

    def test_a_tee_leaves_the_widening_for_the_stack(self):
        code = local_get(0) + WIDEN_S + local_tee(3) + call(1) + local_get(3) + WRAP + call(2)
        self.assertEqual(self.narrow(code)[0], local_get(0) + local_tee(4) + WIDEN_S + call(1) + local_get(4) + call(2))

    def test_zero_high_half_survives_loop_and_wide_reads(self):
        mask = local_get(2) + const(-1 << 32, "i64") + OP["i64.and"] + OP["i64.or"]
        prefix = LOOP + local_get(0) + WIDEN
        suffix = local_set(2) + local_get(1) + local_get(2) + memory_op("i64.store") + local_get(0) + br_if(0) + END
        for initial in (b"", local_get(0) + WIDEN + local_set(2)):
            self.assertEqual(self.narrow(initial + prefix + mask + suffix),
                             (initial + prefix + suffix, ("i64", "i64")))
        # A low-word consumer still gets the existing i32 rewrite.
        code = local_get(0) + WIDEN + mask + local_set(2) + local_get(2) + WRAP
        self.assertEqual(self.narrow(code), (local_get(0) + local_set(4) + local_get(4), ("i64", "i64", "i32")))

    def test_other_writes_parameters_and_different_source_keep_the_mask(self):
        def masked(target, source):
            return (local_get(0) + WIDEN + local_get(source) + const(-1 << 32, "i64") + OP["i64.and"]
                    + OP["i64.or"] + local_set(target) + local_get(target) + call(1))
        for code in (masked(1, 1), masked(2, 1),
                     local_get(0) + WIDEN_S + local_set(2) + masked(2, 2),
                     LOOP + masked(2, 2) + const(-1, "i64") + local_tee(2) + call(1) + local_get(0) + br_if(0) + END):
            self.assertEqual(self.narrow(code), (code, ("i64", "i64")))

    def test_other_reads_writes_and_types_keep_the_local(self):
        widened = local_get(0) + WIDEN + local_set(2)
        for code in (widened + local_get(2) + call(1),                                    # read as i64
                     widened + local_get(2) + WRAP + call(1) + local_get(2) + call(1),
                     widened + const(5, "i64") + local_set(2) + local_get(2) + WRAP + call(1),  # another value
                     widened + local_get(0) + WIDEN_S + local_set(2) + local_get(2) + WRAP + call(1),
                     local_get(0) + WIDEN + local_set(1) + local_get(1) + WRAP + call(1)):      # a parameter
            self.assertEqual(self.narrow(code), (code, ("i64", "i64")))

    def test_undecodable_code_is_unchanged(self):
        code = local_get(0) + WIDEN + local_set(2) + b"\xfd\x0c" + bytes(16) + b"\x1a" + local_get(2) + WRAP + call(1)
        self.assertEqual(self.narrow(code), (code, ("i64", "i64")))


class FloatTests(unittest.TestCase):
    def test_the_constant_of_the_base_goes_to_the_memarg(self):
        offset = local_get(1) + WRAP + const(8, "i32") + OP["i32.mul"]
        self.assertEqual(float_offsets(local_get(0) + const(88, "i32") + ADD + offset + ADD + memory_op("i64.load", offset=4)),
                         local_get(0) + offset + ADD + memory_op("i64.load", offset=92))
        value = local_get(2) + const(1, "i32") + ADD
        self.assertEqual(float_offsets(local_get(0) + const(88, "i32") + ADD + offset + ADD + value + STORE),
                         local_get(0) + offset + ADD + value + memory_op("i32.store", offset=88))

    def test_other_shapes_stay(self):
        offset = local_get(1) + WRAP
        for code in (local_get(0) + const(88, "i32") + OP["i32.sub"] + offset + ADD + LOAD,   # not an addition
                     local_get(0) + const(-8, "i32") + ADD + offset + ADD + LOAD,             # not a field offset
                     local_get(0) + const(1 << 20, "i32") + ADD + offset + ADD + LOAD,        # an address
                     local_get(0) + const(88, "i32") + ADD + offset + OP["i32.sub"] + LOAD,
                     local_get(0) + const(88, "i32") + ADD + offset + ADD + call(1)):         # no access
            self.assertEqual(float_offsets(code), code)


class ProgramTests(unittest.TestCase):
    checked = programs.StackOperandTests.checked
    generate = programs.StackOperandTests.generate
    execute = programs.StackOperandTests.execute
    direct = programs.StackOperandTests.direct
    agree = programs.StackOperandTests.agree

    def test_a_table_indexed_by_a_byte_reads_the_same_and_still_traps(self):
        self.agree('''
        type Table { head: i32, marks: [256]bool }
        fn span(data: []u8, table: ref Table) -> usize {
            mut pos: usize = 0
            while pos < data.len and table.marks[data[pos]] { pos += 1 }
            return pos
        }
        export extern "C" fn probe(first: i32, at: i32) -> i32 {
            mut table = Table {head: 7, marks: [256]bool {repeat false}}
            for i in 'a'..('z' + 1) { table.marks[i] = true }
            table.marks[255] = true
            let data = [6]u8 { 'a', 'z', first as u8, 255, 'b', '{' }
            let counts = [3]i32 { 10, 20, 30 }
            return (span(data, table) as i32) * 100 + counts[at as usize]
        }
        ''', [('probe', [109, 0]), ('probe', [96, 2]), ('probe', [255, 1]), ('probe', [109, 3]), ('probe', [109, -1])],
            [510, 230, 520, None, None])


if __name__ == "__main__":
    unittest.main()
