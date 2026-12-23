"""Ordered bounds checks independent of C emission."""
from dataclasses import dataclass


@dataclass(frozen=True)
class BoundsCheck:
    left: str
    relation: str
    right: str | int
    # Compare both operands reinterpreted as u64. Every length stays below
    # 2**63, so a negative signed operand becomes at least 2**63 and fails
    # any unsigned comparison against a length, or against a value already
    # checked to lie within one.
    unsigned: bool = False


@dataclass(frozen=True)
class AccessPlan:
    parameters: tuple[tuple[str, bool], ...]  # name, signed
    checks: tuple[BoundsCheck, ...]           # trap when a relation holds
    result: str | None = None


# The two plans are immutable all the way down, so every caller shares them.
_INDEX = AccessPlan((("index", True), ("length", False)), (
    BoundsCheck("index", ">=", "length", unsigned=True),
), result="index")
_RANGE = AccessPlan((("start", True), ("end", True), ("length", False)), (
    BoundsCheck("end", ">", "length", unsigned=True),
    BoundsCheck("start", ">", "end", unsigned=True),
))


def plan_index():
    return _INDEX


def plan_range():
    return _RANGE
