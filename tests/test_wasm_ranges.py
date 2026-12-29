"""Direct Wasm drops a check only when the values it tests decide it."""
import json
from pathlib import Path
import random
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from crank_lang.backends.direct_wasm import direct_wasm, wasm_code
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.shared.wasm_binary import OP, Module, const, local_get, local_set, local_tee, uleb
from crank_lang.backends.direct_wasm.wasm_ranges import drop_decided_checks
from tools.checks.conformance import checked

NODE = shutil.which("node")
BLOCK, LOOP, IF, ELSE, END, TRAP = b"\x02\x40", b"\x03\x40", b"\x04\x40", b"\x05", b"\x0b", b"\x00"
GUARD, DROP = IF + TRAP + END, b"\x1a"
LOAD8, LOAD, STORE = b"\x2d\x00\x00", b"\x28\x02\x00", b"\x36\x02\x00"
MAX32 = const(-1, "i32")


def br(depth):
    return b"\x0c" + uleb(depth)


def br_if(depth):
    return b"\x0d" + uleb(depth)


def i32(value):
    return const(value, "i32")


def op(name):
    return OP["i32." + name]


def looped(body):
    """body inside a loop: only functions with one are read."""
    return LOOP + body + END


def clean(body, arity=lambda index: (0, 0)):
    code = drop_decided_checks(looped(body), arity)
    return code[len(LOOP):-len(END)]


def _step(kind, name, by, local=0, total=2):
    """total = local + by or - by, checked as the emitter checks it."""
    code, at, total = local_set(total), local_get(local), local_get(total)
    by = by if isinstance(by, bytes) else const(by, kind)
    signs = at + total + OP[f"{kind}.xor"] + by + total if name == "add" else at + by + OP[f"{kind}.xor"] + at + total
    return (at + by + OP[f"{kind}.{name}"] + code + signs + OP[f"{kind}.xor"] + OP[f"{kind}.and"]
            + const(0, kind) + OP[f"{kind}.lt_s"] + GUARD)


class PrivateShiftTests(unittest.TestCase):
    def graph(self, kind="i32", *, tail=None, caller=None, keep=(), write=b"", second=b""):
        from crank_lang.backends.direct_wasm.wasm_inline import Function, inline_calls

        # The first argument is unknown. The last is a shift count.
        width = 32 if kind == "i32" else 64
        guard = local_get(1) + const(width, kind) + OP[kind + ".ge_u"] + GUARD
        shift = local_get(0) + local_get(1) + OP[kind + ".shr_u"] + DROP
        value = local_get(0)
        call = OP["call"] + uleb(0)
        if caller is None:
            caller = b"".join(value + const(n, kind) + call for n in (0, 8, 16, 24))
            if tail is not None:
                caller += value + tail + call
        functions = {0: Function((kind, kind), None, [], looped(write + guard + shift + second)),
                     1: Function((kind,), None, [], caller)}
        bounds = {}
        inline_calls(functions, {1, *keep}, shift_bounds=bounds)
        code = functions[0].code
        return bounds, drop_decided_checks(code, None, shift_bound=bounds.get(0))

    def test_literal_counts_remove_only_the_proven_checks(self):
        for kind, width in (("i32", 32), ("i64", 64)):
            # An unrelated bounds check in the same loop must survive.
            other = local_get(0) + const(width, kind) + OP[kind + ".ge_u"] + GUARD
            bounds, code = self.graph(kind, tail=const(width - 1, kind), second=other)
            self.assertEqual(bounds, {0: (1, width)})
            self.assertEqual(code, looped(local_get(0) + local_get(1) + OP[kind + ".shr_u"] + DROP + other))

    def test_a_load_between_the_shift_comparison_and_its_guard_stays(self):
        # The comparison waits on the stack while a load sets the operand.
        check = local_get(1) + i32(32) + op("ge_u")
        read = local_get(0) + LOAD + local_set(2)
        shift = local_get(2) + local_get(1) + op("shr_u") + DROP
        code = looped(check + read + GUARD + shift)
        after = drop_decided_checks(code, None, shift_bound=(1, 32))
        self.assertIn(LOAD, after)
        self.assertNotIn(GUARD, after)
        self.assertEqual(after, looped(local_get(0) + LOAD + local_get(1) + op("shr_u") + DROP))

    def test_a_store_before_a_decided_branch_or_emptied_arm_stays(self):
        check = local_get(1) + i32(32) + op("ge_u")
        store = local_get(0) + i32(7) + STORE
        for body in (check + store + br_if(0) + check + GUARD,
                     local_get(0) + store + IF + check + GUARD + END):
            with self.subTest(body=body):
                after = drop_decided_checks(looped(body), None, shift_bound=(1, 32))
                self.assertEqual(after, looped(store))

    def test_every_call_must_pass_a_literal_in_range(self):
        for kind, width in (("i32", 32), ("i64", 64)):
            for arg in (const(-1, kind), const(width, kind), local_get(0),
                        const(1, kind) + const(1, kind) + OP[kind + ".add"]):
                with self.subTest(kind=kind, arg=arg):
                    bounds, code = self.graph(kind, tail=arg)
                    self.assertFalse(bounds)
                    self.assertIn(GUARD, code)

    def test_a_second_reachable_caller_can_veto_the_first(self):
        from crank_lang.backends.direct_wasm.wasm_inline import Function, inline_calls

        check = local_get(0) + i32(32) + op("ge_u") + GUARD
        call = OP["call"] + uleb(0)
        shift = i32(4) + local_get(0) + op("shr_u") + DROP
        functions = {0: Function(("i32",), None, [], looped(check + shift)),
                     1: Function((), None, [], i32(8) + call),
                     2: Function(("i32",), None, [], local_get(0) + call)}
        bounds = {}
        inline_calls(functions, {1}, shift_bounds=bounds)
        self.assertEqual(bounds, {0: (0, 32)})
        inline_calls(functions, {1, 2}, shift_bounds=bounds)
        self.assertFalse(bounds)

    def test_external_unknown_and_reassigned_counts_keep_the_guard(self):
        from crank_lang.backends.shared.wasm_binary import call_indirect
        for options in (dict(keep=(0,)), dict(write=local_get(0) + local_set(1)),
                        dict(write=local_get(0) + local_tee(1) + DROP),
                        dict(caller=i32(1) + i32(2) + OP["call"] + uleb(0) + i32(0) + call_indirect(0))):
            with self.subTest(options=options):
                bounds, code = self.graph(**options)
                self.assertFalse(bounds)
                self.assertIn(GUARD, code)


class RewriteTests(unittest.TestCase):
    def same(self, body):
        self.assertEqual(clean(body), body)

    def gone(self, body, left=b""):
        self.assertEqual(clean(body), left)

    def test_an_interval_decides_a_check_only_from_its_own_edge(self):
        digit = local_get(0) + i32(10) + op("rem_u")
        self.gone(digit + i32(9) + op("gt_u") + GUARD)
        self.same(digit + i32(8) + op("gt_u") + GUARD)
        self.gone(local_get(0) + i32(7) + op("and") + i32(8) + op("ge_u") + GUARD)
        self.same(local_get(0) + i32(8) + op("and") + i32(8) + op("ge_u") + GUARD)
        self.gone(local_get(0) + i32(24) + op("shr_u") + i32(255) + op("gt_u") + GUARD)
        self.same(local_get(0) + i32(23) + op("shr_u") + i32(255) + op("gt_u") + GUARD)
        # A shift by the width is a shift by zero.
        self.same(local_get(0) + i32(32) + op("shr_u") + i32(255) + op("gt_u") + GUARD)

    def test_remainder_carries_an_upper_bound_across_back_edges(self):
        for kind in ("i32", "i64"):
            def number(n): return const(n, kind)
            def operation(name): return OP[f"{kind}.{name}"]
            def write(limit): return local_get(1) + number(limit) + operation("rem_u") + local_set(0)
            def guard(limit): return local_get(0) + number(limit) + operation("ge_u") + GUARD
            def run(entry, update, limit=17):
                check = guard(limit)
                code = entry + looped(check + update + local_get(2) + br_if(0))
                return drop_decided_checks(code, None)
            start = number(0) + local_set(0)
            other = local_get(2) + IF + write(11) + END
            for update in (write(17), other, write(17) + other,
                           write(17).replace(local_set(0), local_tee(0) + DROP)):
                self.assertNotIn(GUARD, run(start, update))
            # The first visit is constrained by entry, later visits by
            # every write, including the ones that may skip a reduction.
            self.assertIn(GUARD, run(b"", write(17)))
            self.assertIn(GUARD, run(number(17) + local_set(0), write(17)))
            unbounded = local_get(1) + local_set(0)
            for update in (write(18) + other, write(0), write(-1),
                           write(17).replace(operation("rem_u"), operation("rem_s")),
                           write(17) + local_get(2) + IF + unbounded + END,
                           write(17) + looped(unbounded), write(17) + local_get(1) + local_tee(0) + DROP):
                self.assertIn(GUARD, run(start, update))

    def test_digest_update_checks_depend_on_the_remainder_and_addend(self):
        def number(n): return const(n, "i64")
        mul = local_get(0) + number(((1 << 64) - 1) // 31) + OP["i64.gt_u"] + GUARD
        product = local_get(0) + number(31) + OP["i64.mul"] + local_tee(1)
        add = OP["i64.add"] + local_tee(2) + local_get(1) + OP["i64.lt_u"] + GUARD
        def run(limit, addend):
            assign = local_get(2) + number(limit) + OP["i64.rem_u"] + local_set(0)
            body = local_get(3) + IF + mul + product + addend + add + assign + END + local_get(3) + br_if(0)
            return drop_decided_checks(number(0) + local_set(0) + looped(body), None)
        word = local_get(3) + OP["i64.extend_i32_u"]
        self.assertNotIn(GUARD, run(1000000007, word))
        self.assertEqual(run(1000000007, local_get(4)).count(GUARD), 1)
        self.assertIn(mul, run(1 << 61, word))

    def test_previous_element_needs_nonwrapping_subtraction_and_same_limit(self):
        for kind in ("i32", "i64"):
            def number(n): return const(n, kind)
            def operation(name): return OP[f"{kind}.{name}"]
            index, limit = local_get(0), local_get(1)
            positive = index + operation("eqz") + GUARD
            bounded = index + limit + operation("gt_u") + GUARD
            previous = index + number(1) + operation("sub")
            check = previous + limit + operation("ge_u") + GUARD
            self.gone(positive + bounded + check, positive + bounded)
            self.gone(positive + bounded + limit + previous + operation("le_u") + GUARD, positive + bounded)
            self.gone(positive + previous + index + operation("ge_u") + GUARD, positive)
            self.same(bounded + check)
            self.same(positive + check)
            self.same(positive + bounded + check.replace(previous, index + number(2) + operation("sub")))
            self.same(positive + bounded + check.replace(previous, index + number(0) + operation("sub")))
            self.same(positive + bounded + previous + local_get(2) + local_tee(1) + operation("ge_u") + GUARD)
            self.same(positive + bounded + local_get(2) + local_set(1) + check)
            self.same(positive + bounded + local_get(2) + local_set(0) + check)
            self.same(positive + bounded.replace(operation("gt_u"), operation("gt_s")) + check)

    def test_short_circuit_previous_element_keeps_the_tee(self):
        # i < length at loop entry. Only the false arm of i == 0 reads
        # i - 1, and its teed value is still needed after the guard.
        position, length = local_get(0), local_get(1)
        prefix = position + length + OP["i64.ge_u"] + br_if(1)
        arm = position + OP["i64.eqz"] + b"\x04\x7f" + i32(1) + ELSE
        previous = position + const(1, "i64") + OP["i64.sub"]
        check = local_tee(2) + length + OP["i64.ge_u"] + GUARD + local_get(2)
        tail = OP["i32.wrap_i64"] + LOAD8 + END + DROP
        self.gone(prefix + arm + previous + check + tail, prefix + arm + previous + tail)
        # A nonzero index goes to the first arm, leaving zero in the second.
        self.same(prefix + arm.replace(OP["i64.eqz"], OP["i64.eqz"] + OP["i32.eqz"])
                  + previous + check + tail)

    def test_a_product_or_shift_that_can_wrap_has_no_floor(self):
        # 128 * 2 ** 25 wraps to zero.
        high = local_get(0) + i32(255) + op("and") + i32(128) + op("or")
        for scale, name in ((1 << 24, "mul"), (24, "shl")):
            self.gone(high + i32(scale) + op(name) + i32(1) + op("lt_u") + GUARD)
            self.same(high + i32(scale * 2 if name == "mul" else scale + 1) + op(name) + i32(1) + op("lt_u") + GUARD)

    def test_a_guard_narrows_to_the_last_value_that_passes(self):
        def above(value):
            return local_get(0) + i32(value) + op("gt_u") + GUARD
        bounded = local_get(0) + i32(10) + op("ge_u") + GUARD
        self.gone(bounded + above(9), bounded)
        self.same(bounded + above(8))
        # The check of x + 1 leaves x below the largest value.
        stepped = local_get(0) + i32(1) + op("add") + local_get(0) + op("lt_u") + GUARD
        self.gone(stepped + above(-2), stepped)
        self.same(stepped + above(-3))
        loaded = local_get(0) + LOAD8 + i32(254) + op("gt_u") + GUARD
        self.same(loaded)
        self.gone(loaded.replace(i32(254), i32(255)), local_get(0) + LOAD8 + DROP)

    def test_a_check_that_always_fails_stays(self):
        self.same(i32(5) + i32(4) + op("gt_u") + GUARD)

    def test_a_check_goes_for_a_sum_that_cannot_wrap(self):
        def step(bound):
            return (local_get(0) + bound + op("ge_u") + GUARD
                    + local_get(0) + i32(1) + op("add") + local_tee(2) + local_get(0) + op("lt_u") + GUARD
                    + local_get(2) + br_if(0))
        before = local_get(0) + local_get(1) + op("ge_u") + GUARD
        self.gone(step(local_get(1)), before + local_get(0) + i32(1) + op("add") + br_if(0))
        # The check of a sum against another local does not show that it did not wrap.
        self.same(local_get(0) + i32(1) + op("add") + local_tee(2) + local_get(1) + op("lt_u") + GUARD
                  + local_get(2) + i32(1) + op("lt_u") + GUARD)
        # x <= limit lets x be the largest value.
        self.same(step(local_get(1)).replace(op("ge_u"), op("gt_u")))

    def test_a_write_or_a_call_ends_the_right_facts(self):
        bounded = local_get(0) + i32(10) + op("ge_u") + GUARD
        test = local_get(0) + i32(10) + op("ge_u") + GUARD
        self.gone(bounded + test, bounded)
        self.gone(bounded + b"\x10\x00" + test, bounded + b"\x10\x00")
        self.same(bounded + local_get(1) + local_set(0) + test)
        # The local changes between the comparison and the branch on it.
        self.same(local_get(0) + i32(10) + op("ge_u") + local_get(1) + local_set(0) + GUARD + test)
        # The sum is compared with a local written since the sum was made.
        self.same(local_get(0) + i32(9) + op("and") + local_tee(2) + i32(1) + op("add") + local_get(1) + local_set(2)
                  + local_get(2) + op("lt_u") + GUARD)

    def test_both_arms_of_an_or_hold_behind_its_false_edge(self):
        outside = local_get(0) + i32(48) + op("lt_u") + local_get(0) + i32(57) + op("gt_u") + op("or") + GUARD
        fits = local_get(0) + i32(48) + op("sub") + i32(9) + op("gt_u") + GUARD
        self.gone(outside + fits, outside)
        self.same(outside.replace(op("or"), op("and")) + fits)

    def test_a_join_keeps_only_what_both_paths_know(self):
        test, used = local_get(2) + i32(9) + op("gt_u") + GUARD, local_get(2) + br_if(0)

        def join(left, right):
            return local_get(0) + IF + left + local_set(2) + ELSE + right + local_set(2) + END + test + used
        self.gone(join(i32(4), i32(9)), join(i32(4), i32(9)).replace(test, b""))
        self.same(join(i32(4), i32(10)))
        self.same(join(i32(4), local_get(1)))
        # An arm that does not run leaves the local as it was before the if.
        self.same(i32(20) + local_set(2) + local_get(0) + IF + i32(4) + local_set(2) + END
                  + local_get(2) + i32(9) + op("gt_u") + GUARD)
        self.same(i32(20) + local_set(2) + BLOCK + BLOCK + local_get(1) + br_if(0) + local_get(0)
                  + b"\x0e\x01\x00\x01" + END + i32(4) + local_set(2) + END + local_get(2) + i32(9) + op("gt_u") + GUARD)
        # A branch out of the block carries its own state to the end.
        self.same(i32(20) + local_set(2) + BLOCK + local_get(0) + br_if(0) + i32(4) + local_set(2) + END
                  + local_get(2) + i32(9) + op("gt_u") + GUARD)

    def test_a_loop_forgets_what_it_writes(self):
        test = local_get(2) + i32(9) + op("gt_u") + GUARD
        def inner(written):
            return (i32(4) + local_set(2) + LOOP + test + local_get(1) + local_set(written) + local_get(0) + br_if(0)
                    + END + local_get(3) + br_if(0))
        self.same(inner(2))
        self.assertNotIn(GUARD, clean(inner(3)))

    def test_signed_checks_need_operands_below_the_sign_bit(self):
        self.gone(local_get(0) + i32(7) + op("and") + i32(8) + op("ge_s") + GUARD)
        self.same(local_get(0) + i32(7) + op("and") + i32(-1) + op("ge_s") + GUARD)
        self.same(local_get(0) + i32(0) + op("lt_s") + GUARD)
        # Sign extension keeps the number only below the sign bit.
        self.same(local_get(0) + b"\xac" + const((1 << 32) - 1, "i64") + OP["i64.gt_u"] + GUARD)
        self.gone(local_get(0) + i32((1 << 31) - 1) + op("and") + b"\xac" + const(1 << 31, "i64") + OP["i64.ge_u"] + GUARD)
        below = local_get(0) + i32(10) + op("ge_s") + GUARD
        self.same(below + local_get(0) + i32(10) + op("ge_u") + GUARD)

    def test_a_condition_keeps_its_effects_and_traps(self):
        never = i32(256) + op("ge_u") + GUARD
        load = local_get(0) + LOAD8
        self.gone(load + never, load + DROP)
        divided = local_get(0) + local_get(1) + op("div_u")
        self.gone(divided + i32(0) + op("lt_u") + GUARD, divided + DROP)
        self.gone(local_get(0) + i32(3) + op("div_u") + i32(0) + op("lt_u") + GUARD)
        # What a condition writes on the way is still written.
        kept = local_get(0) + local_set(2) + local_get(1) + br_if(0) + local_get(2) + br_if(0)
        self.gone(kept.replace(local_set(2), local_tee(2) + i32(0) + op("lt_u") + GUARD), kept)

    def test_a_decided_if_keeps_the_arm_that_runs(self):
        never = local_get(0) + i32(7) + op("and") + i32(8) + op("ge_u")
        call = b"\x10\x00"
        never = never + GUARD + never  # only code with a guard is read
        self.gone(never + IF + call + br(1) + END + call + call, call + call)
        self.gone(never + IF + call + ELSE + call + local_get(1) + br_if(0) + call + END,
                  BLOCK + call + local_get(1) + br_if(0) + call + END)
        self.gone(never + br_if(0) + call, call)

    def test_a_write_dies_only_when_no_path_reads_it(self):
        gone = i32(1) + i32(2) + op("gt_u") + GUARD
        dead = local_get(0) + local_set(2) + local_get(1) + local_set(2) + local_get(2) + br_if(0)
        self.gone(gone + dead, local_get(0) + DROP + local_get(1) + br_if(0))
        # Read again behind a region, or before any write in its own.
        for reader in (BLOCK + local_get(2) + br_if(0) + END, local_get(2) + br_if(0)):
            self.gone(gone + reader + local_get(0) + local_set(2), reader + local_get(0) + local_set(2))
        # A branch jumps over the write in front of an unreachable that is no guard's.
        jump = (local_get(0) + local_set(2) + BLOCK + local_get(1) + br_if(0) + local_get(1) + local_set(2) + TRAP + END
                + local_get(2) + br_if(0))
        self.gone(gone + jump, jump)

    def test_an_earlier_comparison_answers_the_same_question(self):
        def below(left, right, name="ge_u"):
            return local_get(left) + local_get(right) + op(name) + GUARD
        self.gone(below(0, 1) + below(0, 1), below(0, 1))
        self.gone(below(0, 1) + below(1, 0, "le_u"), below(0, 1))
        self.gone(below(0, 1, "gt_u") + below(0, 1, "gt_u"), below(0, 1, "gt_u"))
        self.same(below(0, 1, "gt_u") + below(0, 1))
        self.same(below(0, 1) + below(1, 0))
        # Another value, or an answer that only one path has.
        self.same(below(0, 1) + local_get(2) + local_set(1) + below(0, 1))
        self.same(local_get(2) + IF + below(0, 1) + local_get(2) + br_if(1) + END + below(0, 1))
        self.same(below(0, 1) + LOOP + below(0, 1) + local_get(2) + local_set(0) + local_get(3) + br_if(0) + END)
        kept = below(0, 1) + LOOP + local_get(2) + local_set(3) + local_get(3) + br_if(0) + END
        self.gone(kept.replace(LOOP, LOOP + below(0, 1)), kept.replace(local_set(3) + local_get(3), b""))
        # A signed answer says nothing about the unsigned question.
        self.same(below(0, 1, "ge_s") + below(0, 1))

    def test_a_cell_keeps_its_value_until_memory_may_change(self):
        def cell(offset, base=0):
            return local_get(base) + b"\x28\x02" + uleb(offset)

        def check(length=cell(4)):
            return local_get(1) + length + op("ge_u") + GUARD
        self.gone(check() + check(), check())
        self.gone(check() + local_get(2) + local_set(3) + local_get(3) + br_if(0) + check(),
                  check() + local_get(2) + br_if(0))
        store = local_get(2) + local_get(2) + STORE
        for between in (store, b"\x10\x00", local_get(2) + local_set(0), local_get(2) + local_set(1)):
            self.same(check() + between + check())
        self.same(check() + check(cell(8)))
        self.same(check() + check(cell(4, 2)))
        self.same(check() + LOOP + check() + store + local_get(3) + br_if(0) + END)
        # Two sums of one base and one offset name one cell; another offset does not.
        shifted = local_get(0) + i32(16) + op("add") + b"\x28\x02\x04"
        self.gone(check(shifted) + check(shifted), check(shifted))
        self.same(check(shifted) + check(shifted.replace(i32(16), i32(20))))
        copied = local_get(0) + i32(16) + op("add") + local_tee(2) + b"\x28\x02\x04"
        self.gone(check(copied) + check(cell(4, 2)) + local_get(2) + br_if(0), check(copied) + local_get(2) + br_if(0))

    def test_a_read_goes_only_when_an_earlier_one_reached_its_cell(self):
        read = local_get(0) + LOAD8
        never = i32(256) + op("ge_u") + GUARD
        self.gone(read + br_if(0) + read + never, read + br_if(0))
        self.gone(local_get(1) + IF + read + br_if(1) + END + read + never,
                  local_get(1) + IF + read + br_if(1) + END + read + DROP)
        wide = local_get(0) + LOAD
        self.gone(read + br_if(0) + wide + i32(0) + op("lt_u") + GUARD, read + br_if(0) + wide + DROP)

    def test_a_signed_step_needs_room_for_the_whole_step(self):
        for kind, top in (("i32", (1 << 31) - 1), ("i64", (1 << 63) - 1)):
            def ge(name, bound, kind=kind):
                return local_get(0) + bound + OP[f"{kind}.{name}"] + GUARD

            def number(value, kind=kind):
                return const(value, kind)

            def step(name, by, kind=kind):
                return _step(kind, name, by) + local_get(2) + local_set(0)
            low, end = -top - 1, local_get(1)
            for before, name, by, fits in (
                    (ge("ge_s", end), "add", 1, True), (ge("gt_s", end), "add", 1, False),
                    (ge("ge_s", end), "add", 2, False), (ge("ge_s", end), "add", -1, False),
                    (ge("ge_s", end), "sub", -1, True), (ge("ge_s", end), "sub", 1, False),
                    (ge("le_s", end), "sub", 1, True), (ge("lt_s", end), "sub", 1, False),
                    (ge("le_s", end), "sub", 2, False), (ge("le_s", end), "add", -1, True),
                    (ge("ge_u", end), "add", 1, False), (b"", "add", 1, False), (b"", "sub", 1, False),
                    (b"", "add", 0, True),
                    # The last end that leaves room for the step, and the one behind it.
                    (ge("ge_s", number(top)), "add", 1, True), (ge("gt_s", number(top - 1)), "add", 1, True),
                    (ge("ge_s", number(top - 2)), "add", 3, True), (ge("ge_s", number(top - 1)), "add", 3, False),
                    (ge("le_s", number(low + 2)), "sub", 3, True), (ge("le_s", number(low + 1)), "sub", 3, False),
                    (ge("lt_s", number(low + 1)), "sub", 1, True), (ge("lt_s", number(low)), "sub", 1, False),
                    (ge("ge_s", number(0)), "add", top, True), (ge("ge_s", number(1)), "add", top, True),
                    (ge("ge_s", number(2)), "add", top, False),
                    (ge("lt_s", number(0)), "add", low, True), (ge("lt_s", number(-1)), "add", low, False),
                    (ge("ge_s", number(0)), "sub", low, True), (ge("ge_s", number(1)), "sub", low, False)):
                with self.subTest(kind=kind, before=before.hex(), name=name, by=by):
                    code = before + step(name, by)
                    self.assertEqual(clean(code).count(OP[f"{kind}.xor"]), 0 if fits else 2)

    def test_a_signed_step_is_checked_when_anything_differs(self):
        below = local_get(0) + local_get(1) + op("ge_s") + GUARD
        self.assertNotIn(op("xor"), clean(below + _step("i32", "add", 1)))
        for code in (
                # The counter is written between the test and the step.
                below + local_get(3) + local_set(0) + _step("i32", "add", 1),
                below + local_get(0) + i32(1) + op("add") + local_set(0) + _step("i32", "add", 1),
                # Another local steps, or the sum is another one.
                below + _step("i32", "add", 1, local=3),
                below + _step("i32", "add", 1).replace(i32(1), i32(2), 1),
                below + _step("i32", "add", 1).replace(local_set(2), local_set(2) + local_get(3) + local_set(2)),
                below + _step("i32", "add", 1).replace(local_get(0), local_get(3), 1),
                # The test is about the sign of something else, or only one path made it.
                below + _step("i32", "add", 1).replace(op("lt_s"), op("eq")),
                below + _step("i32", "add", 1).replace(op("lt_s"), op("gt_s")),
                # One of the four operands is another value: the sum, the step (odd, so
                # it is at least 1), and the counter of a step down.
                below + _step("i32", "add", 1).replace(local_get(0) + local_get(2), local_get(0) + local_get(3)),
                below + _step("i32", "add", 1).replace(i32(1) + local_get(2), local_get(3) + i32(1) + op("or") + local_get(2)),
                below.replace(op("ge_s"), op("le_s")) + _step("i32", "sub", 1).replace(
                    local_get(0) + local_get(2), local_get(3) + local_get(2)),
                below + _step("i32", "add", 1).replace(op("and"), op("or")),
                below + _step("i32", "add", 1).replace(i32(0), i32(1)),
                local_get(3) + IF + below + END + _step("i32", "add", 1),
                below + LOOP + _step("i32", "add", 1) + local_get(2) + local_set(0) + local_get(3) + br_if(0) + END):
            with self.subTest(code=code.hex()):
                self.assertEqual(clean(code + local_get(2) + br_if(0)).count(op("xor")), 2)

    def test_leaving_at_the_end_makes_an_inclusive_test_strict(self):
        within = local_get(0) + local_get(1) + op("gt_s") + GUARD
        for left, right in ((0, 1), (1, 0)):
            last = local_get(left) + local_get(right) + op("eq") + br_if(1)
            code = BLOCK + within + last + _step("i32", "add", 1) + local_get(2) + local_set(0) + END
            self.assertNotIn(op("xor"), clean(code))
            self.assertIn(op("xor"), clean(code.replace(op("eq"), op("ne"))))
            self.assertIn(op("xor"), clean(code.replace(op("gt_s"), op("gt_u"))))
            self.assertIn(op("xor"), clean(code.replace(last, last + local_get(3) + local_set(0))))
        # That the end is at most the counter says nothing of a step up.
        self.assertIn(op("xor"), clean(code.replace(op("gt_s"), op("lt_s"))))

    def test_a_sum_and_a_test_keep_their_own_width(self):
        # The sum of two i64 is no more than 2 ** 32, that of two i32 wraps to zero.
        wide = local_get(0) + b"\xad" + const(1, "i64") + OP["i64.add"]
        wrapped = local_get(0) + i32(1) + op("add") + b"\xad"
        below = local_get(4) + wide + OP["i64.ge_u"] + GUARD
        self.gone(below + below, below)
        self.same(below + below.replace(wide, wrapped))
        # A sum at 64 bits that is tested at 32, where it can overflow.
        small = b"\xa7"
        value = local_get(0) + i32((1 << 31) - 1) + op("and") + b"\xad" + local_set(4)
        code = (value + local_get(4) + const(1, "i64") + OP["i64.add"] + local_set(5)
                + local_get(4) + small + local_get(5) + small + op("xor") + i32(1) + local_get(5) + small + op("xor")
                + op("and") + i32(0) + op("lt_s") + GUARD)
        self.same(code)
        # What a test says of the i32 is not so of the i64 it extends to.
        below = local_get(0) + i32(5) + op("ge_s") + GUARD
        extended = local_get(0) + b"\xad"
        self.same(below + extended + const(5, "i64") + OP["i64.ge_s"] + GUARD)
        self.same(below + local_get(4) + const(5, "i64") + OP["i64.lt_s"] + GUARD
                  + extended + local_get(4) + OP["i64.ge_s"] + GUARD)

    def test_a_signed_question_has_the_answer_of_its_interval(self):
        def test(name, value):
            return local_get(0) + i32(value) + op(name) + GUARD
        below = test("ge_s", 10)
        self.gone(below + test("gt_s", 9), below)
        self.same(below + test("gt_s", 8))
        self.gone(below + test("ge_s", 10), below)
        self.gone(test("lt_s", -5) + test("lt_s", -5), test("lt_s", -5))
        self.same(test("lt_s", -5) + test("lt_s", -4))
        self.same(below + test("gt_u", 9))
        self.gone(local_get(0) + i32(-8) + op("or") + local_tee(2) + i32(-9) + op("le_s") + GUARD + local_get(2) + br_if(0),
                  local_get(0) + i32(-8) + op("or") + br_if(0))

    def test_code_it_cannot_read_and_code_without_a_loop_stay(self):
        gone = i32(1) + i32(2) + op("gt_u") + GUARD
        self.assertEqual(drop_decided_checks(gone, None), gone)
        self.same(gone + local_get(0) + b"\x11\x00\x00")
        self.same(gone + b"\xfd\x0c" + bytes(16) + DROP)


SOURCE = """fn digits(seed: u32) -> u64 {
    mut rest = seed
    mut sum: u64 = 0
    while rest > 0 {
        sum += ((48 + rest % 10) as u8) as u64
        rest = rest / 10
    }
    return sum
}
fn main() -> i32 { return digits(4096) as i32 }
"""


class ModuleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.source = Path(folder.name, "ranges.crk")
        cls.source.write_text(SOURCE)
        cls.ir = checked(cls.source)

    def module(self, **flags):
        backend = DirectWasmBackend(self.ir)
        for name, value in flags.items():
            setattr(backend, name, value)
        return backend.generate()[0]

    def test_module_is_verified_smaller_and_deterministic(self):
        after = self.module(audit_ir=True)
        self.assertEqual(after, self.module())
        with mock.patch.object(direct_wasm, "drop_decided_checks", lambda code, arity: code):
            self.assertLess(len(after), len(self.module()))

    def test_debug_modules_do_not_run_the_pass(self):
        with mock.patch.object(direct_wasm, "drop_decided_checks", side_effect=AssertionError("debug code changed")):
            self.module(trap_reports=True)
            self.module(trap_reports=True, line_table=True)


STEPS = """fn stepped(start: KIND, end: KIND) -> KIND {
    mut mixed: KIND = 0
    LOOP
    return mixed
}
fn main() -> i32 { return stepped(1, 4) as i32 }
"""


class SignedStepTests(unittest.TestCase):
    def signs(self, loop, kind):
        """How many sign tests of an overflow check the function keeps."""
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder, "step.crk")
            source.write_text(STEPS.replace("LOOP", loop).replace("KIND", kind))
            backend = DirectWasmBackend(checked(source), inline_calls=False)
        kept = []

        def seen(code, arity):
            kept.append(drop_decided_checks(code, arity).count(const(0, kind) + OP[kind + ".lt_s"] + IF + TRAP))
            return drop_decided_checks(code, arity)
        with mock.patch.object(direct_wasm, "drop_decided_checks", seen):
            return backend.generate()[0], sum(kept)

    def test_for_and_while_lose_the_check_alike(self):
        body = "mixed = mixed ^ i"
        for kind in ("i32", "i64"):
            ranged, kept = self.signs(f"for i in start..end {{ {body} }}", kind)
            written, left = self.signs(f"mut i = start  while i < end {{ {body}  i += 1 }}", kind)
            self.assertEqual((ranged, kept, left), (written, 0, 0))
            for loop, checks in (
                    (f"for i in start..=end {{ {body} }}", 0),
                    (f"mut i = start  while i > end {{ {body}  i -= 1 }}", 0),
                    (f"mut i = start  while i < 1000 {{ {body}  i += 7 }}", 0),
                    (f"mut i = start  while i <= end {{ {body}  i += 1 }}", 1),
                    (f"mut i = start  while i >= end {{ {body}  i -= 1 }}", 1),
                    (f"mut i = start  while i < end {{ {body}  i += 2 }}", 1),
                    (f"mut i = start  while i != end {{ {body}  i += 1 }}", 1),
                    (f"mut i = start  while i < end {{ {body}  i = mixed  i += 1 }}", 1),
                    # The first step uses up the room below the end.
                    (f"mut i = start  while i < end {{ {body}  i += 1  i += 1 }}", 1)):
                with self.subTest(kind=kind, loop=loop):
                    self.assertEqual(self.signs(loop, kind)[1], checks)


_NARROW = (0, 1, 2, 3, 7, 8, 9, 10, 31, 32, 255, 256, (1 << 31) - 1, 1 << 31, (1 << 32) - 2, (1 << 32) - 1)
_WIDE = _NARROW + (1 << 32, (1 << 63) - 1, 1 << 63, (1 << 64) - 2, (1 << 64) - 1)
_BINARY = ("add", "add", "sub", "sub", "mul", "div_u", "rem_u", "and", "or", "xor", "shl", "shr_u")
_TESTS = ("eq", "ne", "lt_u", "gt_u", "le_u", "ge_u", "lt_s", "gt_s", "le_s", "ge_s")
_KINDS = ("i32", "i32", "i64", "i64", "i32", "i64", "i32", "i32")  # four parameters, four locals
_FUEL, _BASES = len(_KINDS), (6, 7)  # the bases only ever hold a small address


class _Comparisons:
    """One random function that asks how the same few values compare, again and
    again, while loops, arms, writes and stores change some of them.

    The values are i32 locals 0 and 1 and two cells behind base 6. Every answer
    is folded into local 4, so a wrong one shows in the result."""

    def __init__(self, seed):
        self.random = random.Random(seed)
        self.operands = [local_get(0), local_get(1), self.cell(0), self.cell(4), self.cell(4, shifted=True)]
        start = b"".join(local_get(6) + local_get(at) + b"\x36\x02" + uleb(4 * at) for at in range(2))
        self.code = start + self.statements(3, 0) + LOOP + self.statements(6, 1) + _spend() + br_if(0) + END
        self.code += local_get(4) + i32(31) + op("mul") + local_get(0) + op("xor") + b"\xad"

    def cell(self, offset, shifted=False):
        base = local_get(6) + (i32(offset) + op("add") if shifted else b"")
        return base + b"\x28\x02" + uleb(0 if shifted else offset)

    def test(self):
        pair = self.random.sample(self.operands, 2)
        return b"".join(pair) + op(self.random.choice(("lt_u", "ge_u", "gt_u", "le_u")))

    def statements(self, count, depth):
        return b"".join(self.statement(depth) for _ in range(self.random.randint(2, count)))

    def statement(self, depth):
        roll, note = self.random.random(), local_get(4) + i32(5) + op("mul") + i32(1) + op("add") + local_set(4)
        if roll < 0.5 or depth > 3:
            return self.test() + IF + note + END
        if roll < 0.53:
            return self.test() + GUARD
        if roll < 0.7:
            source = self.random.choice(self.operands) + i32(self.random.choice((1, -1, 1 << 31))) + op("add")
            if self.random.random() < 0.5:
                return source + local_set(self.random.choice((0, 1)))
            return local_get(6) + source + b"\x36\x02" + uleb(self.random.choice((0, 4)))
        if roll < 0.8:
            otherwise = ELSE + self.statements(3, depth + 1) if self.random.random() < 0.5 else b""
            return self.test() + IF + self.statements(3, depth + 1) + otherwise + END
        if roll < 0.9:
            return BLOCK + self.test() + br_if(0) + self.statements(3, depth + 1) + END
        return LOOP + self.statements(4, depth + 1) + _spend() + self.test() + op("and") + br_if(0) + END


class _Counters:
    """One random function of signed counters: loops up and down, by one and by
    more, to ends that are values or constants at the edges of the type, with
    bodies that sometimes write the counter or its end.

    An overflow check that holds is folded into local 7 or traps."""

    def __init__(self, seed):
        self.random = random.Random(seed)
        self.code = self.statements(2, 0) + self.loop(0) + self.statements(2, 0)
        for local, kind in enumerate(_KINDS):
            self.code += local_get(local) + (b"\xad" if kind == "i32" else b"")
            self.code += OP["i64.xor"] + const(0x100000001b3, "i64") + OP["i64.mul"] if local else b""

    def constant(self, kind):
        half = 1 << (31 if kind == "i32" else 63)
        return const(self.random.choice((0, 1, -1, 2, -2, 3, -3, 7, half - 1, half - 2, half - 3, half - 4, half - 8,
                                         -half, 1 - half, 2 - half, 3 - half, 8 - half)), kind)

    def operand(self, kind):
        local = self.random.choice((0, 0, 1, 6) if kind == "i32" else (2, 2, 3))
        return local_get(local) if self.random.random() < 0.7 else self.constant(kind)

    def test(self, kind=None):
        kind = kind or self.random.choice(("i32", "i64"))
        name = self.random.choice(("lt_s", "ge_s", "gt_s", "le_s", "lt_s", "ge_s", "gt_s", "le_s", "eq", "ne", "lt_u"))
        return self.operand(kind) + self.operand(kind) + OP[f"{kind}.{name}"]

    def step(self, kind):
        """A checked step of the counter, or of another local into it."""
        counter, total = (0, 4) if kind == "i32" else (2, 5)
        local = counter if self.random.random() < 0.9 else counter + 1
        by = (const(self.random.choice((1, 1, 1, -1, 2, 3, 7)), kind) if self.random.random() < 0.85
              else self.constant(kind))
        code = _step(kind, self.random.choice(("add", "sub")), by, local, total)
        if self.random.random() < 0.7:
            code = code.replace(GUARD, IF + self.note() + END)
        return code + local_get(total) + local_set(counter)

    def note(self):
        return local_get(7) + i32(5) + op("mul") + i32(self.random.randint(1, 9)) + op("add") + local_set(7)

    def loop(self, depth):
        kind = self.random.choice(("i32", "i64"))
        leave = self.test(kind) + br_if(1)
        if self.random.random() < 0.3:  # an inclusive loop leaves at its end
            last = local_get(0) + local_get(1) + op("eq") if kind == "i32" else local_get(2) + local_get(3) + OP["i64.eq"]
            leave += self.statements(1, depth + 1) + last + br_if(1)
        body = self.statements(2, depth + 1) if self.random.random() < 0.5 else b""
        return BLOCK + LOOP + leave + body + self.step(kind) + _spend() + br_if(0) + END + END

    def statements(self, count, depth):
        return b"".join(self.statement(depth) for _ in range(self.random.randint(1, count)))

    def statement(self, depth):
        roll, kind = self.random.random(), self.random.choice(("i32", "i64"))
        if roll < 0.3 or depth > 3:
            return self.step(kind)
        if roll < 0.45:
            return self.operand(kind) + local_set(self.random.choice((0, 1, 6) if kind == "i32" else (2, 3)))
        if roll < 0.55:
            return self.test() + IF + self.note() + END
        if roll < 0.65:
            return self.test() + GUARD
        if roll < 0.72:  # the same number at the other width
            return (local_get(2) + b"\xa7" + local_set(0) if kind == "i32"
                    else local_get(0) + self.random.choice((b"\xac", b"\xad")) + local_set(2))
        if roll < 0.9:
            otherwise = ELSE + self.statements(2, depth + 1) if self.random.random() < 0.5 else b""
            return self.test() + IF + self.statements(2, depth + 1) + otherwise + END
        return self.loop(depth + 1)


def _spend():
    """One unit of fuel, down to zero: every loop ends when none is left."""
    return local_get(_FUEL) + local_get(_FUEL) + i32(0) + op("ne") + op("sub") + local_tee(_FUEL)


class _Program:
    """One random function whose checks are often, not always, decided.

    Few locals and constants close to each other make facts meet the checks
    that use them. Most tests guard a write instead of a trap, so a wrong
    answer shows in the result and does not end the run."""

    def __init__(self, seed):
        self.random = random.Random(seed)
        self.code = self.statements(4, 0) + LOOP + self.statements(4, 1) + _spend() + br_if(0) + END
        for local, kind in enumerate(_KINDS):
            self.code += local_get(local) + (b"\xad" if kind == "i32" else b"")
            self.code += OP["i64.xor"] + const(0x100000001b3, "i64") + OP["i64.mul"] if local else b""

    def pick(self, kind):
        return self.random.choice([at for at, held in enumerate(_KINDS) if held == kind and at not in _BASES])

    def load(self, kind):
        """A read of one of a few cells, through a base or a sum with it."""
        base = local_get(self.random.choice(_BASES))
        if self.random.random() < 0.4:
            base += i32(8) + op("add") + (local_tee(self.random.choice(_BASES)) if self.random.random() < 0.1 else b"")
        name, width = ("i32", b"\x28\x02") if kind == "i32" else ("i64", b"\x29\x03")
        return base + width + uleb(self.random.choice((0, 8)))

    def constant(self, kind):
        number, bits = self.random.choice(_NARROW if kind == "i32" else _WIDE), 32 if kind == "i32" else 64
        return const(number - (number >> bits - 1 << bits), kind)

    def value(self, kind, depth=0):
        roll = self.random.random()
        if roll < 0.25 or depth > 3:
            return local_get(self.pick(kind))
        if roll < 0.35:
            return self.constant(kind)
        if roll < 0.45:
            return self.load(kind)
        if roll < 0.6:
            return local_get(self.pick(kind)) + self.constant(kind) + OP[f"{kind}.{self.random.choice(_BINARY)}"]
        if roll < 0.66:
            return self.value("i32", depth + 1) + i32(255) + op("and") + (LOAD8 if kind == "i32" else b"\x31\x00\x00")
        if roll < 0.72:
            return self.value(kind, depth + 1) + local_tee(self.pick(kind))
        if roll < 0.8:
            return (self.value("i64", depth + 1) + b"\xa7" if kind == "i32"
                    else self.value("i32", depth + 1) + self.random.choice((b"\xac", b"\xad")))
        if roll < 0.84 and kind == "i32":
            return self.test(depth + 1)
        if roll < 0.88:
            result = b"\x7f" if kind == "i32" else b"\x7e"
            return (self.test(depth + 1) + b"\x04" + result + self.value(kind, depth + 1) + ELSE
                    + self.value(kind, depth + 1) + END)
        return self.value(kind, depth + 1) + self.value(kind, depth + 1) + OP[f"{kind}.{self.random.choice(_BINARY)}"]

    def test(self, depth=0):
        roll, kind = self.random.random(), self.random.choice(("i32", "i64"))
        relation = OP[f"{kind}.{self.random.choice(_TESTS)}"]
        if roll < 0.2:
            return local_get(self.pick(kind)) + self.constant(kind) + relation
        if roll < 0.35:  # the same few operands, so that a test meets an earlier one
            first, second = (self.random.choice((local_get(self.pick(kind)), self.load(kind))) for _ in range(2))
            return first + second + relation
        if roll < 0.42:
            return self.value(kind, depth + 1) + OP[kind + ".eqz"]
        if roll < 0.55 and depth < 3:
            return self.test(depth + 1) + self.test(depth + 1) + self.random.choice((op("or"), op("and"), op("or") + op("eqz")))
        if roll < 0.7:  # the overflow check of an add
            term, total = self.pick(kind), self.pick(kind)
            return (local_get(term) + self.random.choice((self.constant(kind), self.value(kind, depth + 2)))
                    + OP[kind + ".add"] + local_tee(total) + local_get(self.random.choice((term, term, total)))
                    + self.random.choice((OP[kind + ".lt_u"], OP[kind + ".lt_u"], relation)))
        return self.value(kind, depth + 1) + self.random.choice((self.constant(kind), self.value(kind, depth + 1))) + relation

    def statements(self, count, depth):
        return b"".join(self.statement(depth) for _ in range(self.random.randint(1, count)))

    def write(self):
        if self.random.random() < 0.1:
            return self.value("i32") + i32(56) + op("and") + local_set(self.random.choice(_BASES))
        kind = self.random.choice(("i32", "i64"))
        return self.value(kind) + local_set(self.pick(kind))

    def statement(self, depth):
        """depth counts the regions open around it."""
        roll = self.random.random()
        if roll < 0.25 or depth > 4:
            return self.write()
        if roll < 0.35:
            return self.test() + GUARD
        if roll < 0.55:
            local = self.pick("i32")
            return self.test() + IF + local_get(local) + i32(self.random.randint(1, 99)) + op("xor") + local_set(local) + END
        if roll < 0.6:
            if self.random.random() < 0.5:
                return local_get(self.random.choice(_BASES)) + self.value("i64") + b"\x37\x03\x08"
            return self.value("i32") + i32(255) + op("and") + self.value("i32") + b"\x3a\x00\x00"
        if roll < 0.7:
            last = self.random.choice((b"", br(0), TRAP, self.test() + br_if(0)))
            return BLOCK + self.test() + br_if(0) + self.statements(2, depth + 1) + last + END
        if roll < 0.85:
            body = self.test() + IF + self.statements(3, depth + 1)
            return body + (ELSE + self.statements(3, depth + 1) if self.random.random() < 0.5 else b"") + END
        if roll < 0.92:
            return (BLOCK + BLOCK + self.write() + self.value("i32") + b"\x0e\x01\x00\x01" + END
                    + self.statements(2, depth + 1) + END)
        return LOOP + self.statements(3, depth + 1) + _spend() + self.test() + op("and") + br_if(0) + END


_RUNNER = """
const fs = require('fs')
const [modulePath, inputs] = [process.argv[2], JSON.parse(process.argv[3])]
const { exports: e } = new WebAssembly.Instance(new WebAssembly.Module(fs.readFileSync(modulePath)))
const memory = new Uint8Array(e.memory.buffer)
const run = (f, input) => {
  for (let i = 0; i < 512; i++) memory[i] = i * 37
  let result
  try { result = f(input[0], input[1], BigInt(input[2]), BigInt(input[3]), 6).toString() }
  catch (error) { if (!(error instanceof WebAssembly.RuntimeError)) throw error; result = error.message }
  return result + ':' + Buffer.from(memory.subarray(0, 512)).toString('base64')
}
let traps = 0, returns = 0
for (const name of Object.keys(e).filter(name => name.startsWith('a')))
  for (const input of inputs) {
    const [a, b] = [run(e[name], input), run(e['b' + name.slice(1)], input)]
    if (a !== b) { console.log(JSON.stringify({ name, input, a: a.split(':')[0], b: b.split(':')[0] })); process.exit(1) }
    if (/^-?\\d/.test(a)) returns++; else traps++
  }
console.log(JSON.stringify({ traps, returns }))
"""


def compare_random(seeds, program=_Program):
    """(process, functions changed): run each program before and after rewrite."""
    module, changed = Module(), 0
    module.declare_memory(1, export="memory")
    params, locals_ = (*_KINDS[:4], "i32"), _KINDS[4:]
    for seed in seeds:
        # The fuel is the last parameter, so the locals move up by one.
        code = b"".join(raw if not 0x20 <= kind <= 0x22 or local < 4 else bytes((kind,)) + uleb(
            4 if local == _FUEL else local + 1) for kind, local, raw in wasm_code.decode(program(seed).code))
        after = drop_decided_checks(code, None)
        changed += after != code
        for prefix, body in (("a", code), ("b", after)):
            module.define_function(module.declare_function(params, "i64", export=f"{prefix}{seed}"), locals_, body)
    values = random.Random(1)
    inputs = [[values.choice(_NARROW) for _ in range(2)] + [str(values.choice(_WIDE)) for _ in range(2)] for _ in range(24)]
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory, "module.wasm")
        path.write_bytes(module.encode())
        return subprocess.run([NODE, "-e", _RUNNER, "x", str(path), json.dumps(inputs)], capture_output=True, text=True,
                              timeout=120), changed


@unittest.skipUnless(NODE, "Node is not installed")
class RandomProgramTests(unittest.TestCase):
    def test_random_programs_keep_results_traps_and_memory(self):
        for program, changes, traps in ((_Program, 300, 1000), (_Comparisons, 200, 100), (_Counters, 600, 1000)):
            with self.subTest(program=program.__name__):
                result, changed = compare_random(range(1500), program)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                report = json.loads(result.stdout)
                self.assertGreater(changed, changes)
                self.assertGreater(report["traps"], traps)
                self.assertGreater(report["returns"], 1000)


if __name__ == "__main__":
    unittest.main()
