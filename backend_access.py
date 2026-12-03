"""Ordered bounds checks independent of C emission."""
from dataclasses import dataclass


@dataclass(frozen=True)
class BoundsCheck:
    left: str
    relation: str
    right: str | int
    # Compare as nonnegative magnitudes only after preceding signed checks pass.
    unsigned: bool = False


@dataclass(frozen=True)
class AccessPlan:
    parameters: tuple[tuple[str, bool], ...]  # name, signed
    checks: tuple[BoundsCheck, ...]           # trap when a relation holds
    result: str | None = None


def plan_index():
    return AccessPlan((("index", True), ("length", False)), (
        BoundsCheck("index", "<", 0),
        BoundsCheck("index", ">=", "length", unsigned=True),
    ), result="index")


def plan_range():
    return AccessPlan((("start", True), ("end", True), ("length", False)), (
        BoundsCheck("start", "<", 0),
        BoundsCheck("end", "<", "start"),
        BoundsCheck("end", ">", "length", unsigned=True),
    ))
