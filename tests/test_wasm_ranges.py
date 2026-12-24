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
from crank_lang.backends.direct_wasm.wasm_binary import OP, Module, const, local_get, local_set, local_tee, uleb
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
        for program, changes, traps in ((_Program, 300, 1000), (_Comparisons, 200, 100)):
            with self.subTest(program=program.__name__):
                result, changed = compare_random(range(1500), program)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                report = json.loads(result.stdout)
                self.assertGreater(changed, changes)
                self.assertGreater(report["traps"], traps)
                self.assertGreater(report["returns"], 1000)


if __name__ == "__main__":
    unittest.main()
