"""Differences that cannot go below zero, shared by every backend.

A `mut` local `i` of an unsigned integer type whose only writes after its
declaration are `i += e` never decreases: each `+=` is checked, so it traps
instead of wrapping. When an immutable local `b` is bound from `i` itself
(`let b = i`), or is `i`'s initializer (`mut i = b`), every read of `i`
in `b`'s scope is at least `b`, so `i - b` cannot underflow and is emitted
without its check (SPEC "Monotone offsets"). The interpreter keeps the check,
which can never fail.
"""
from crank_lang.integer_types import INTEGER_RANGES
from crank_lang.ir.bounds_facts import may_write_wide_use
from crank_lang.semantics.liveness import expression_children

NONE = frozenset()


def _walk(node):
    pending = [node]
    while pending:
        item = pending.pop()
        yield item
        pending.extend(item.children)
        pending.extend(item.attrs.get("body", ()))
        pending.extend(item.attrs.get("else", ()))


def _unsigned(node):
    ty = node.attrs.get("resolved")
    if ty is None or ty.args or ty.elem is not None: return False
    bounds = INTEGER_RANGES.get(ty.name)
    return bounds is not None and bounds[0] == 0


def _name(node):
    return node.attrs.get("binding") if node.kind == "name" else None


def _may_lower(node, binding):
    """Whether `binding` appears in `node` other than as a read or the target of `+=`."""
    pending = [(node, None)]
    while pending:
        item, parent = pending.pop()
        if item.kind == "name" and item.attrs.get("binding") == binding and not (
                parent is not None and parent.kind == "assign" and parent.value == "+="
                and parent.children[0] is item) and may_write_wide_use(item, parent):
            return True
        pending.extend((child, item) for child in expression_children(item))
        pending.extend((child, item) for child in item.attrs.get("body", ()))
        pending.extend((child, item) for child in item.attrs.get("else", ()))
    return False


def monotone_offsets(fn):
    """Ids of the `i - b` nodes of `fn` whose operands make the check unreachable."""
    binds, differences = [], []
    for root in fn.children:
        for node in _walk(root):
            if node.kind == "bind" and node.children: binds.append(node)
            elif (node.kind == "binary" and node.value == "-" and len(node.children) == 2
                  and all(_name(child) is not None for child in node.children) and _unsigned(node)):
                differences.append(node)
    if not differences: return NONE
    mutable = {node.attrs.get("binding"): node for node in binds if node.attrs.get("mutable")}
    immutable = {node.attrs.get("binding"): node for node in binds if not node.attrs.get("mutable")}
    pairs = set()
    for binding, node in mutable.items():
        base = _name(node.children[-1])
        if base in immutable and not immutable[base].attrs.get("borrow_alias"): pairs.add((binding, base))
    for binding, node in immutable.items():
        counter = _name(node.children[-1])
        if counter in mutable and not node.attrs.get("borrow_alias"): pairs.add((counter, binding))
    if not pairs: return NONE
    growing = {counter: not any(_may_lower(root, counter) for root in fn.children) for counter, _ in pairs}
    found = set()
    for node in differences:
        counter, base = (_name(child) for child in node.children)
        if (counter, base) in pairs and growing[counter]: found.add(id(node))
    return frozenset(found)


def module_monotone_offsets(functions):
    """Every proven difference of a lowered module, for emitters that inline."""
    found = set()
    for fn in functions.values(): found |= monotone_offsets(fn)
    return frozenset(found)
