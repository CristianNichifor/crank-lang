"""Cheaper C for checks that stay: the same test and the same trap in another form.

Nothing here rests on a proof. Each helper gives the result and the trap of the plain
checked operations for every pair of operands; it only asks first what holds in nearly
every round, in a form that Clang can hoist and that tells it more about the operands.
"""

from typing import NamedTuple

from crank_lang.integer_types import INTEGER_TYPES

# C computes narrower types in int, so only these keep their own arithmetic.
WIDE_UNSIGNED = frozenset(name for name, row in INTEGER_TYPES.items() if not row.signed and row.bits >= 32)
SUM_BELOW, SUM_AT_MOST, SHORT_SHIFT = "+<", "+<=", "<<short"


def _plain_read(node):
    """Whether reading `node` neither traps nor changes anything: a name, a literal, or a field or length of one."""
    while node.kind == "member" and len(node.children) == 1:
        node = node.children[0]
    return node.kind == "literal" or (node.kind == "name" and node.attrs.get("binding") is not None)


class ComparedSum(NamedTuple):
    """A comparison of `x + K` with y, as `x + K < y` (strict) or `x + K <= y`, or the negation of it."""
    total: object  # the node x + K
    base: object
    offset: object
    limit: object
    strict: bool
    negated: bool
    sum_first: bool


def compared_sum(node):
    """The ComparedSum of a comparison between `x + K`, with a literal K >= 1, and a plain read y, else None.

    y may be read before the sum is checked, as reading it has no effect."""
    if node.value not in {"<", "<=", ">", ">="}: return None
    for sum_first in (True, False):
        total, limit = node.children if sum_first else reversed(node.children)
        ty = total.attrs.get("resolved")
        if (total.kind != "binary" or total.value != "+" or ty is None or ty.name not in WIDE_UNSIGNED
                or limit.attrs.get("resolved") != ty or not _plain_read(limit)):
            continue
        base, offset = total.children
        if offset.kind != "literal": base, offset = offset, base
        if offset.kind != "literal" or type(offset.value) is not int or not 0 < offset.value <= INTEGER_TYPES[ty.name].high:
            continue
        # From the side of the sum: `x + K > y` is the negation of `x + K <= y`.
        relation = node.value if sum_first else {"<": ">", "<=": ">=", ">": "<", ">=": "<="}[node.value]
        return ComparedSum(total, base, offset, limit, relation in {"<", ">="}, relation in {">", ">="}, sum_first)
    return None


def storage_key(node):
    """The fact key (see bounds_facts.key_binding) of a name or of a field of a name, else None."""
    if node.kind == "name": return node.attrs.get("binding")
    if node.kind == "member" and node.children[0].kind == "name" and node.value != "len":
        binding = node.children[0].attrs.get("binding")
        return None if binding is None else (binding, node.value)
    return None


def largest(node):
    """An upper bound of an unsigned value, from literals, masks, widening casts and shifts by a literal."""
    ty = INTEGER_TYPES.get(getattr(node.attrs.get("resolved"), "name", None))
    if ty is None or ty.signed: return None
    if node.kind == "literal":
        return node.value if type(node.value) is int and 0 <= node.value <= ty.high else ty.high
    if node.kind == "cast" and len(node.children) == 1:
        inner = largest(node.children[0])
        return ty.high if inner is None else min(ty.high, inner)
    if node.kind == "binary" and node.value == "&":
        return min(ty.high, *(ty.high if bound is None else bound for bound in map(largest, node.children)))
    if node.kind == "binary" and node.value == ">>":
        count, bound = node.children[1], largest(node.children[0])
        if count.kind == "literal" and type(count.value) is int and 0 <= count.value < ty.bits and bound is not None:
            return bound >> count.value
    return ty.high


def shift_room(node):
    """(largest value, most count) when a count up to the second loses no bit of any value up to the first, else None.

    A literal count is one test already."""
    value, count = node.children
    ty = getattr(node.attrs.get("resolved"), "name", None)
    if ty not in WIDE_UNSIGNED or count.kind == "literal": return None
    most = largest(value)
    if most is None: return None
    room = INTEGER_TYPES[ty].bits - max(1, most.bit_length())
    return (most, room) if room else None


def helper_text(ty, form, ctype, overflow, site_parameter, site):
    """(C name, definition) of the helper for `form` in type `ty`."""
    if form == SHORT_SHIFT:
        # The first test also says that `most` bounds a, so a wrong bound would only cost time.
        name = f"uni_short_shl_{ty}"
        return name, (f"static {ctype} {name}({ctype} a, {ctype} b, {ctype} most, {ctype} room{site_parameter}) {{ "
                      f"if (a <= most && b <= room) return ({ctype})(a << b); return uni_checked_{ty}_shl(a, b{site}); }}")
    # a + k does not wrap and lies below end exactly when k < end and a < end - k, and that
    # difference cannot wrap. Else the sum traps, or it is not below.
    relation, name = ("<", f"uni_sum_below_{ty}") if form == SUM_BELOW else ("<=", f"uni_sum_at_most_{ty}")
    return name, (f"static __attribute__((always_inline)) inline uni_u8 {name}({ctype} a, {ctype} k, {ctype} end{site_parameter}) {{ "
                  f"if (k {relation} end && a {relation} end - k) return 1; "
                  f"if (a > ({ctype})~k) {overflow}; return 0; }}")
