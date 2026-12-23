"""Additions that only count completed calls, shared by every backend.

A function qualifies when it returns a plain 64-bit integer and every return
is a sum of direct self-calls and non-negative literals totalling at most one.
By induction each result is at most the number of calls of that function that
have returned, so a sum can only overflow after 2^63 calls have run to
completion; no other bound (slice length, stack depth) is assumed. Any other
return shape keeps every addition checked. The interpreter, native C, Clang
Wasm and Direct Wasm all ask this one analysis, so they agree on which
additions wrap instead of carrying an overflow check.
"""
from crank_lang.integer_types import INTEGER_TYPES

WIDE = frozenset(row.name for row in INTEGER_TYPES.values() if row.bits == 64)
NONE = frozenset()


def call_count_additions(fn, functions, call_parts, resolve=lambda ty: ty):
    """Return the ids of the `+` nodes of `fn` that only count its calls.

    `functions` maps a callee name to its declaration: a call counts as a
    self-call only when its callee resolves to `fn` itself, never by name
    alone. `resolve` maps a node type to the concrete type in effect.
    """
    ret = resolve(fn.attrs.get("return"))
    if ret is None or ret.name not in WIDE or ret.args or ret.elem is not None: return NONE
    returns, pending, seen = [], list(fn.children), set()
    while pending:
        item = pending.pop()
        if isinstance(item, (list, tuple)): pending.extend(item)
        elif isinstance(item, dict): pending.extend(item.values())
        elif hasattr(item, "kind") and hasattr(item, "attrs"):
            if id(item) in seen: continue
            seen.add(id(item))
            # A nested declaration has returns of its own; stay conservative.
            if item.kind == "fn": return NONE
            if item.kind == "return": returns.append(item)
            pending.extend(item.children); pending.extend(item.attrs.values())
    sums = set()
    def weight(n):
        resolved = n.attrs.get("resolved")
        if resolved is None or resolve(resolved) != ret: return None
        if n.kind == "literal":
            return n.value if type(n.value) is int and 0 <= n.value <= 1 else None
        if n.kind == "call":
            callee = n.children[0]
            if callee.kind not in {"name", "member"} or "enum_constructor" in n.attrs: return None
            return 0 if functions.get(call_parts(n)[0]) is fn else None
        if n.kind == "binary" and n.value == "+":
            a, b = weight(n.children[0]), weight(n.children[1])
            if a is None or b is None: return None
            sums.add(id(n))
            return a + b
        return None
    try:
        for statement in returns:
            if len(statement.children) != 1: return NONE
            total = weight(statement.children[0])
            if total is None or total > 1: return NONE
    finally: weight = None  # its own closure cell would keep the program until a full collection
    return frozenset(sums)


def module_call_count_additions(functions, call_parts):
    """Every qualifying addition of a lowered module, for emitters that inline."""
    found = set()
    for fn in functions.values(): found |= call_count_additions(fn, functions, call_parts)
    return frozenset(found)


def wrap(value, type_name):
    """Two's-complement result of an unchecked 64-bit addition."""
    value &= (1 << 64) - 1
    return value - (1 << 64) if type_name == "i64" and value >> 63 else value
