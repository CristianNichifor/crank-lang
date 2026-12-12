"""Numeric planning boundaries, independent of any target emitter."""
from dataclasses import FrozenInstanceError
import math
import unittest

from crank_lang.backends.shared.backend_ops import CheckKind as C, OperationKind as O
from crank_lang.backends.shared.backend_ops import numeric_type, plan_arithmetic, plan_cast


class NumericPlanTests(unittest.TestCase):
    def kinds(self, plan):
        return tuple(check.kind for check in plan.checks)

    def test_numeric_widths_and_exact_integer_bounds(self):
        for name, bits, signed in [("u8", 8, False), ("i32", 32, True),
                                   ("u32", 32, False), ("i64", 64, True),
                                   ("u64", 64, False), ("usize", 64, False)]:
            with self.subTest(name=name):
                ty = numeric_type(name)
                self.assertEqual((ty.bits, ty.signed), (bits, signed))
                bounds = ty.bounds
                self.assertEqual(bounds.lower, -(2 ** (bits - 1)) if signed else 0)
                self.assertEqual(bounds.upper, 2 ** (bits - int(signed)))
                for value, allowed in [(bounds.lower - 1, False),
                                       (bounds.lower, True),
                                       (bounds.upper - 1, True),
                                       (bounds.upper, False)]:
                    self.assertEqual(bounds.contains(value), allowed)
        for name in ("f32", "f64"):
            self.assertIsNone(numeric_type(name).signed)
            self.assertIsNone(numeric_type(name).bounds)

    def test_integer_overflow_is_checked_on_mathematical_result(self):
        cases = [("+", "u8", 255 + 1), ("-", "u8", 0 - 1),
                 ("*", "i32", (2 ** 30) * 2),
                 ("-", "i64", 0 - (-2 ** 63))]
        for op, name, result in cases:
            with self.subTest(op=op, name=name):
                plan = plan_arithmetic(op, name)
                self.assertEqual(self.kinds(plan), (C.OVERFLOW,))
                self.assertFalse(plan.checks[0].bounds.contains(result))
                self.assertTrue(plan.checks[0].bounds.contains(0))

    def test_division_and_remainder_have_different_minimum_cases(self):
        for name in ("i32", "i64"):
            division = plan_arithmetic("/", name)
            remainder = plan_arithmetic("%", name)
            self.assertEqual(self.kinds(division),
                             (C.DIVISION_ZERO, C.DIVISION_MIN_NEG_ONE))
            self.assertIsNone(division.min_neg_one_result)
            self.assertEqual(self.kinds(remainder), (C.DIVISION_ZERO,))
            self.assertEqual(remainder.min_neg_one_result, 0)
        for name in ("u8", "u32", "u64", "usize"):
            for op in ("/", "%"):
                plan = plan_arithmetic(op, name)
                self.assertEqual(self.kinds(plan), (C.DIVISION_ZERO,))
                self.assertIsNone(plan.min_neg_one_result)

    def test_shifts_check_count_before_left_shift_overflow(self):
        for name in ("u8", "i32", "u32", "i64", "u64", "usize"):
            for op in ("<<", ">>"):
                plan = plan_arithmetic(op, name)
                self.assertEqual(self.kinds(plan), (C.SHIFT_COUNT, C.OVERFLOW)
                                 if op == "<<" else (C.SHIFT_COUNT,))
                count = plan.checks[0].bounds
                for value, allowed in [(-1, False), (0, True),
                                       (plan.result.bits - 1, True),
                                       (plan.result.bits, False)]:
                    self.assertEqual(count.contains(value), allowed)
        bounds = plan_arithmetic("<<", "i32").checks[1].bounds
        self.assertTrue(bounds.contains(-1 * 2 ** 31))
        self.assertFalse(bounds.contains(1 * 2 ** 31))

    def test_float_arithmetic_has_no_checks(self):
        # IEEE 754: float division by zero gives an infinity or NaN, not a trap.
        for name in ("f32", "f64"):
            for op in ("+", "-", "*", "/"):
                self.assertEqual(plan_arithmetic(op, name).checks, ())
        for op in ("&", "|", "^"):
            self.assertEqual(plan_arithmetic(op, "i64").checks, ())

    def test_integer_cast_check_selection(self):
        cases = [("i64", "i32", (C.CAST_RANGE,)),
                 ("i32", "u8", (C.CAST_NEGATIVE, C.CAST_UPPER_BOUND)),
                 ("i32", "u64", (C.CAST_NEGATIVE,)),
                 ("i64", "usize", (C.CAST_NEGATIVE,)),
                 ("u64", "i64", (C.CAST_UPPER_BOUND,)),
                 ("u32", "i32", (C.CAST_UPPER_BOUND,)),
                 ("u64", "u8", (C.CAST_UPPER_BOUND,)),
                 ("u32", "i64", ()), ("u8", "u32", ()),
                 ("i32", "i64", ()), ("usize", "u64", ())]
        for source, target, kinds in cases:
            with self.subTest(source=source, target=target):
                plan = plan_cast(source, target)
                self.assertEqual(self.kinds(plan), kinds)
                self.assertEqual(plan.kind, O.CAST)
                self.assertEqual(plan.operands, (numeric_type(source),))
                self.assertEqual(plan.result, numeric_type(target))
                self.assertFalse(plan.truncate_before_checks)

    def test_float_cast_truncates_before_ordered_range_check(self):
        for source in ("f32", "f64"):
            for target in ("u8", "i32", "u32", "i64", "u64", "usize"):
                plan = plan_cast(source, target)
                self.assertTrue(plan.truncate_before_checks)
                self.assertEqual(self.kinds(plan), (C.FLOAT_CAST_RANGE,))
                bounds = plan.checks[0].bounds
                for bad in (math.nan, math.inf, -math.inf, float(bounds.upper)):
                    self.assertFalse(bounds.contains(bad))
                self.assertTrue(bounds.contains(float(bounds.lower)))
                self.assertTrue(bounds.contains(math.trunc(
                    math.nextafter(float(bounds.upper), -math.inf))))
        bounds = plan_cast("f64", "u8").checks[0].bounds
        self.assertFalse(bounds.contains(-0.75))
        self.assertTrue(bounds.contains(math.trunc(-0.75)))
        self.assertTrue(bounds.contains(math.trunc(255.99)))
        self.assertFalse(bounds.contains(math.trunc(256.0)))

    def test_casts_to_float_and_identity_need_no_checks(self):
        for source in ("u8", "i32", "u32", "i64", "u64", "usize", "f32", "f64"):
            for target in (source, "f32", "f64"):
                plan = plan_cast(source, target)
                self.assertEqual(plan.checks, ())
                self.assertFalse(plan.truncate_before_checks)

    def test_plans_are_deeply_immutable_and_hashable(self):
        plan = plan_arithmetic("<<", "i32")
        self.assertEqual(len({plan, plan_arithmetic("<<", "i32")}), 1)
        for obj, field, value in [(plan, "checks", ()),
                                  (plan.result, "bits", 8),
                                  (plan.checks[0], "kind", C.OVERFLOW),
                                  (plan.checks[0].bounds, "upper", 100)]:
            with self.assertRaises(FrozenInstanceError):
                setattr(obj, field, value)

    def test_invalid_requests_fail_explicitly(self):
        for name in ("bool", "str", "isize", "f16", "T", "array"):
            with self.assertRaises(ValueError):
                plan_arithmetic("+", name)
            with self.assertRaises(ValueError):
                plan_cast("i32", name)
            with self.assertRaises(ValueError):
                plan_cast(name, "i32")
        for op in ("%", "<<", ">>", "&", "|", "^"):
            with self.assertRaises(ValueError):
                plan_arithmetic(op, "f32")
        for op in ("==", "and", "**"):
            with self.assertRaises(ValueError):
                plan_arithmetic(op, "i32")


INTEGERS = ("u8", "i32", "u32", "i64", "u64", "usize")


def plan_traps(plan, value):
    """Whether the planned checks, run in order, reject an exact source value."""
    for check in plan.checks:
        if check.kind is C.CAST_NEGATIVE and value < 0:
            return True
        if check.kind is C.CAST_UPPER_BOUND and value >= check.bounds.upper:
            return True
        if check.kind is C.CAST_RANGE and not check.bounds.contains(value):
            return True
    return False


class CastPlanTableTests(unittest.TestCase):
    """Every integer cast pair: a check is omitted only when the source range proves it."""

    def test_every_integer_pair_traps_exactly_outside_the_target(self):
        for source_name in INTEGERS:
            source = numeric_type(source_name).bounds
            for target_name in INTEGERS:
                target = numeric_type(target_name).bounds
                plan = plan_cast(source_name, target_name)
                edges = {source.lower, source.upper - 1, -1, 0, 1,
                         target.lower - 1, target.lower, target.upper - 1, target.upper}
                for value in sorted(v for v in edges if source.contains(v)):
                    with self.subTest(source=source_name, target=target_name, value=value):
                        self.assertEqual(plan_traps(plan, value), not target.contains(value))

    def test_checks_are_minimal_and_ordered(self):
        for source_name in INTEGERS:
            for target_name in INTEGERS:
                source = numeric_type(source_name).bounds
                target = numeric_type(target_name).bounds
                kinds = [check.kind for check in plan_cast(source_name, target_name).checks]
                with self.subTest(source=source_name, target=target_name):
                    self.assertEqual(len(kinds), len(set(kinds)))
                    contained = target.lower <= source.lower and source.upper <= target.upper
                    self.assertEqual(kinds == [], contained)
                    if C.CAST_NEGATIVE in kinds and C.CAST_UPPER_BOUND in kinds:
                        self.assertLess(kinds.index(C.CAST_NEGATIVE), kinds.index(C.CAST_UPPER_BOUND))
                    if C.CAST_NEGATIVE in kinds:
                        self.assertLess(source.lower, 0)
                    if C.CAST_UPPER_BOUND in kinds:
                        self.assertGreater(source.upper, target.upper)


if __name__ == "__main__":
    unittest.main()
