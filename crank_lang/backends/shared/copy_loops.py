"""Loops that copy one run of numbers, which a Wasm backend moves at once.

    while i < end { to[i + a] = from[i + b]   i += 1 }

copy_loop() recognises this shape, also as `for i in s..end`. A backend emits
in front of the unchanged loop: when at least BULK_ROUNDS rounds remain, every
one of them is inside both runs and no store reaches an element that a later
round reads, move all elements at once and set i to end. The loop then has no
round left. In any other case nothing is written and the loop runs as it
always did, so a check that fails still fails in its own round, behind the
stores of the rounds before it, and an overlap repeats elements as the loop
does. Native code needs none of this: Clang does it there.
"""
from typing import NamedTuple

from crank_lang.integer_types import INTEGER_TYPES

# A short run stays a loop: it must pay for the tests in front of it.
BULK_ROUNDS = 16
_RUNS = frozenset(("array", "slice", "buffer"))


class Side(NamedTuple):
    """One run: the name it is read through, and what the index adds to i."""
    run: object
    sign: str  # "+", "-" or "" for i itself
    offset: object  # a usize name or literal, None for i itself


class CopyLoop(NamedTuple):
    index: object
    end: object
    to: Side
    source: Side


def _usize_name(node):
    return node.kind == "name" and node.attrs["resolved"].name == "usize" and "binding" in node.attrs


def _fixed(node, index):
    """A usize that reads the same in every round and has no effect."""
    if node.kind == "literal":
        return type(node.value) is int and node.attrs["resolved"].name == "usize" and node.value < 1 << 31
    return _usize_name(node) and node.attrs["binding"] != index


def _side(node, index):
    if node.kind != "index" or "proof" in node.attrs: return None
    run, at = node.children
    if run.kind != "name" or "binding" not in run.attrs or run.attrs["resolved"].name not in _RUNS: return None
    if _usize_name(at) and at.attrs["binding"] == index: return Side(run, "", None)
    if at.kind != "binary" or at.value not in ("+", "-") or at.attrs["resolved"].name != "usize": return None
    first, second = at.children
    if at.value == "+" and not (_usize_name(first) and first.attrs["binding"] == index): first, second = second, first
    if not (_usize_name(first) and first.attrs["binding"] == index and _fixed(second, index)): return None
    return Side(run, at.value, second)


def copy_loop(n):
    """The CopyLoop that while node n is, or None."""
    body, condition = n.attrs["body"], n.children[0]
    if len(body) != 2 or condition.kind != "binary" or condition.value != "<": return None
    store, step = body
    if store.kind != "assign" or store.value != "=" or step.kind != "assign" or step.value != "+=": return None
    name, end = condition.children
    if not _usize_name(name): return None
    index = name.attrs["binding"]
    stepped, one = step.children
    if not (_usize_name(stepped) and stepped.attrs["binding"] == index and one.kind == "literal" and one.value == 1):
        return None
    measured = end.children[0] if end.kind == "member" and end.value == "len" else None
    if measured is None:
        if not _fixed(end, index): return None
    elif measured.kind != "name" or "binding" not in measured.attrs or measured.attrs["resolved"].name not in _RUNS:
        return None
    to, source = (_side(side, index) for side in store.children)
    if to is None or source is None: return None
    # An end that a short array or a literal gives leaves no room for enough rounds.
    if end.kind == "literal" and end.value < BULK_ROUNDS: return None
    size = measured.attrs["resolved"].size if measured is not None else None
    if type(size) is int and size < BULK_ROUNDS: return None
    element = store.children[0].attrs["resolved"]
    if element != store.children[1].attrs["resolved"] or element.name not in INTEGER_TYPES and element.name not in ("f32", "f64"):
        return None
    return CopyLoop(name, end, to, source)


def within(side, loop):
    """Whether i < end alone keeps side's index inside its run: the end is the run's own length."""
    end = loop.end
    return (side.offset is None and end.kind == "member"
            and end.children[0].attrs["binding"] == side.run.attrs["binding"])
