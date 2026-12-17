"""Immutable numeric plans, independent of target instructions and source text.

Factories consume concrete numeric type names from typed IR. Operands must
already have been evaluated, in language order, and have the declared types.
Checks describe semantic obligations, not a particular checking algorithm.
OVERFLOW checks the mathematical result against the result type's bounds;
an emitter must check before any operation with undefined overflow behavior.
Defined wrapping operations may detect overflow before exposing the result.

Integer division truncates toward zero; remainder has the dividend's sign.
Left shift means checked multiplication by 2**count (including negative left
operands). Signed right shift is arithmetic; unsigned right shift is logical.
The shift count must be in [0, operand width), matching the existing C backend.
Floating arithmetic rounds to the result type and follows IEEE 754: it never
traps, so division by either signed zero gives an infinity or NaN. Only integer
division and remainder check the divisor. Casts to floats have no trap checks.

For float-to-integer casts, truncate toward zero before FLOAT_CAST_RANGE, using
ordered comparisons so NaN and infinities fail; natively the C backend instead
tests the untruncated value against the equivalent open lower bound (no libm
trunc call). Bounds remain exact integers;
their power-of-two endpoints are exactly representable in f64. Widen f32 to f64
before truncation/comparison, as the reference backend does. Integer CAST_RANGE
must be checked without first narrowing or changing the source signedness.
"""

from dataclasses import dataclass
from enum import Enum

from crank_lang.integer_types import INTEGER_TYPES


class OperationKind(Enum):
    ADD = "add"
    SUBTRACT = "sub"
    MULTIPLY = "mul"
    DIVIDE = "div"
    REMAINDER = "mod"
    SHIFT_LEFT = "shl"
    SHIFT_RIGHT = "shr"
    BIT_AND = "and"
    BIT_OR = "or"
    BIT_XOR = "xor"
    CAST = "cast"


class CheckKind(Enum):
    OVERFLOW = "overflow"
    DIVISION_ZERO = "division_zero"
    DIVISION_MIN_NEG_ONE = "division_min_neg_one"
    SHIFT_COUNT = "shift_count"
    CAST_NEGATIVE = "cast_negative"
    CAST_UPPER_BOUND = "cast_upper_bound"
    CAST_RANGE = "cast_range"
    FLOAT_CAST_RANGE = "float_cast_range"


@dataclass(frozen=True)
class Bounds:
    """Half-open allowed range. Ordered containment also rejects NaN."""

    lower: int
    upper: int

    def contains(self, value: int | float) -> bool:
        return self.lower <= value < self.upper


@dataclass(frozen=True)
class NumericType:
    name: str
    bits: int
    signed: bool | None

    @property
    def bounds(self) -> Bounds | None:
        if self.signed is None:
            return None
        return Bounds(-(1 << (self.bits - 1)) if self.signed else 0,
                      1 << (self.bits - int(self.signed)))


@dataclass(frozen=True)
class Check:
    """Trap obligation; count/zero checks use RHS, cast checks use the source.

    DIVISION_MIN_NEG_ONE rejects (result.bounds.lower, -1).
    OVERFLOW uses the exact mathematical result, not a wrapped result.
    CAST_NEGATIVE rejects source < 0 and precedes CAST_UPPER_BOUND, which
    rejects source >= bounds.upper. CAST_RANGE checks both endpoints and is
    used only for signed-to-signed narrowing. Emitters may use upper - 1 as
    an inclusive maximum, avoiding an unrepresentable signed upper literal.
    """

    kind: CheckKind
    bounds: Bounds | None = None


@dataclass(frozen=True)
class OperationPlan:
    kind: OperationKind
    operands: tuple[NumericType, ...]
    result: NumericType
    checks: tuple[Check, ...] = ()
    truncate_before_checks: bool = False
    # A non-trapping special case, handled before executing signed remainder.
    min_neg_one_result: int | None = None


_NUMERIC_TYPES = {"f32": NumericType("f32", 32, None), "f64": NumericType("f64", 64, None),
                  **{name: NumericType(name, row.bits, row.signed)
                     for name, row in INTEGER_TYPES.items()}}


def numeric_type(name: str) -> NumericType:
    """Describe a language scalar; usize is 64-bit on every current target."""
    found = _NUMERIC_TYPES.get(name)
    if found is None:
        raise ValueError(f"Unsupported numeric type: {name!r}")
    return found


def plan_arithmetic(op: str, type_name: str) -> OperationPlan:
    """Plan a same-type binary operation; negation can use subtraction from 0.

    Comparisons, literals, boolean operations, and evaluation sequencing are
    outside this finite numeric-planning step. Invalid requests fail explicitly.
    """
    kinds = {"+": OperationKind.ADD, "-": OperationKind.SUBTRACT,
             "*": OperationKind.MULTIPLY, "/": OperationKind.DIVIDE,
             "%": OperationKind.REMAINDER, "<<": OperationKind.SHIFT_LEFT,
             ">>": OperationKind.SHIFT_RIGHT, "&": OperationKind.BIT_AND,
             "|": OperationKind.BIT_OR, "^": OperationKind.BIT_XOR}
    if op not in kinds:
        raise ValueError(f"Unsupported numeric operator: {op!r}")
    ty = numeric_type(type_name)
    if ty.signed is None and op not in {"+", "-", "*", "/"}:
        raise ValueError(f"Operator {op!r} requires integer operands")
    checks = []
    special_result = None
    if op in {"/", "%"} and ty.signed is not None:
        checks.append(Check(CheckKind.DIVISION_ZERO))
        if ty.signed:
            if op == "/":
                checks.append(Check(CheckKind.DIVISION_MIN_NEG_ONE))
            else:
                special_result = 0
    if op in {"<<", ">>"}:
        checks.append(Check(CheckKind.SHIFT_COUNT, Bounds(0, ty.bits)))
    if ty.signed is not None and op in {"+", "-", "*", "<<"}:
        checks.append(Check(CheckKind.OVERFLOW, ty.bounds))
    return OperationPlan(kinds[op], (ty, ty), ty, tuple(checks),
                         min_neg_one_result=special_result)


def plan_cast(source_name: str, target_name: str) -> OperationPlan:
    """Plan numeric conversion, omitting range checks proven by source bounds."""
    source, target = numeric_type(source_name), numeric_type(target_name)
    checks = ()
    truncate = False
    if target.signed is not None:
        if source.signed is None:
            truncate = True
            checks = (Check(CheckKind.FLOAT_CAST_RANGE, target.bounds),)
        elif source.signed and target.signed:
            if target.bits < source.bits:
                checks = (Check(CheckKind.CAST_RANGE, target.bounds),)
        else:
            if source.signed and not target.signed:
                checks = (Check(CheckKind.CAST_NEGATIVE),)
            if source.bounds.upper > target.bounds.upper:
                checks += (Check(CheckKind.CAST_UPPER_BOUND, target.bounds),)
    return OperationPlan(OperationKind.CAST, (source,), target, checks, truncate)


def report_path(file):
    """A source path for a trap report: one line of visible characters, cut on the left so that the rest of the report fits."""
    text = "".join(c if c.isprintable() else c.encode("unicode_escape").decode() for c in file)
    data = text.encode()
    return text if len(data) <= 700 else "..." + data[-697:].decode("utf-8", "ignore")
