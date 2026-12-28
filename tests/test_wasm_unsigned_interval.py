"""Unsigned interval tests in log_summary.entry.digit and sort.parse."""
from types import SimpleNamespace
import unittest

from crank_lang.backends.direct_wasm import wasm_numeric
from crank_lang.backends.direct_wasm.direct_wasm import FunctionEmitter, _rewritten
from crank_lang.backends.direct_wasm.wasm_tidy import tidy
from crank_lang.backends.shared.wasm_binary import OP, call, const, local_get, local_tee, memory_op


def interval(low=48, high=57, *, first=local_get(0), second=local_get(0), ty="u8", outside=False):
    emitter = SimpleNamespace(backend=SimpleNamespace(audit_ir=False))
    left = first + const(low, "i32") + wasm_numeric.comparison("<" if outside else ">=", ty).stack_ops
    right = second + const(high, "i32") + wasm_numeric.comparison(">" if outside else "<=", ty).stack_ops
    return FunctionEmitter.boolean_branch(emitter, SimpleNamespace(value="or" if outside else "and"), left, right)


def clean(code):
    return tidy(code, 2, 1, (), lambda index: (0, 1))[0]


class UnsignedIntervalTests(unittest.TestCase):
    def test_digit_uses_one_comparison_and_no_branch(self):
        emitted = interval()
        rewritten, cells = _rewritten(emitted, 2, lambda index: (0, 1))
        self.assertFalse(cells)
        result = clean(rewritten)
        self.assertEqual(result, local_get(0) + const(48, "i32") + OP["i32.sub"]
                         + const(9, "i32") + OP["i32.le_u"])
        self.assertLess(len(result), len(emitted))
        for value in (*range(256), 1 << 31, 0xffffffff):
            self.assertEqual(48 <= value <= 57, ((value - 48) & 0xffffffff) <= 9)

    def test_sort_digit_rejection_after_flattening(self):
        for low, high in ((48, 57), (1, 1), (127, 255), (1, 0x7fffffff)):
            with self.subTest(low=low, high=high):
                rewritten, _ = _rewritten(interval(low, high, outside=True), 2, lambda _: (0, 1))
                result = clean(rewritten)
                self.assertEqual(result, local_get(0) + const(low, "i32") + OP["i32.sub"]
                                 + const(high - low, "i32") + OP["i32.gt_u"])
                self.assertLess(len(result), len(rewritten))
                for value in (*range(256), high, high + 1, 0xffffffff):
                    self.assertEqual(value < low or value > high, ((value - low) & 0xffffffff) > high - low)

    def test_rejection_tee_and_following_guard_survive(self):
        prefix = call(0) + local_tee(0)
        suffix = local_get(0) + const(10, "i32") + OP["i32.eq"] + OP["i32.or"]
        emitted = interval(first=prefix, outside=True) + suffix
        rewritten, _ = _rewritten(emitted, 2, lambda _: (0, 1))
        self.assertEqual(clean(rewritten), prefix + const(48, "i32") + OP["i32.sub"]
                         + const(9, "i32") + OP["i32.gt_u"] + suffix)

    def test_rejection_requires_ordered_unsigned_bounds_and_the_same_read(self):
        for code in (interval(57, 48, outside=True), interval(-1, 57, outside=True),
                     interval(ty="i32", outside=True), interval(second=local_get(1), outside=True),
                     interval(second=call(0), outside=True),
                     interval(second=local_get(0) + memory_op("i32.load8_u"), outside=True)):
            with self.subTest(code=code):
                rewritten, _ = _rewritten(code, 2, lambda _: (0, 1))
                self.assertEqual(clean(rewritten), rewritten)

    def test_inlined_argument_is_evaluated_once_and_tee_kept_when_read(self):
        prefix = call(0) + local_tee(0)
        code = interval(100, 120, first=prefix) + local_get(0) + OP["i32.add"]
        self.assertEqual(clean(code), prefix + const(100, "i32") + OP["i32.sub"]
                         + const(20, "i32") + OP["i32.le_u"] + local_get(0) + OP["i32.add"])

    def test_near_misses_keep_the_branch(self):
        for code in (interval(57, 48), interval(ty="i32"), interval(second=local_get(1)),
                     interval(second=call(0)), interval(second=local_get(0) + memory_op("i32.load8_u")),
                     interval().replace(OP["else"] + const(0, "i32"), OP["else"] + const(1, "i32"))):
            with self.subTest(code=code):
                self.assertEqual(clean(code), code)
