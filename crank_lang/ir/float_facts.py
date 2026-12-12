"""Sign facts about floating-point IR expressions.

A value that can never compare below zero is +0.0 or above, -0.0, or NaN.
`sqrt` traps only on a value below zero, so its domain check is redundant
for such a value and every backend may drop it without changing a result.

Only rules that hold for every IEEE 754 input, infinities and NaN included,
are used; division is left out because x / -0.0 is negative.
"""

FLOAT_TYPES = frozenset({"f32", "f64"})


def is_float(node):
    ty = node.attrs.get("resolved")
    return getattr(ty, "name", None) in FLOAT_TYPES


def same_pure_read(a, b):
    """True when a and b read one place with no effect in between.

    A name or a field chain over a name reads memory only, so evaluating it
    twice inside one expression yields the same value both times."""
    if a.kind != b.kind: return False
    if a.kind == "name":
        binding = a.attrs.get("binding")
        return binding is not None and binding == b.attrs.get("binding")
    if a.kind == "member":
        return a.value == b.value and same_pure_read(a.children[0], b.children[0])
    return False


def never_negative(node, nonnegative_bindings):
    """True when node's floating-point value never compares below zero.

    nonnegative_bindings holds the binding ids of immutable locals whose
    initializer was already proven never negative."""
    kind = node.kind
    if kind == "literal":
        value = node.value
        return type(value) in (int, float) and value >= 0
    if kind == "name":
        return node.attrs.get("binding") in nonnegative_bindings
    if kind == "binary" and len(node.children) == 2:
        a, b = node.children
        if node.value == "*":
            # x * x is a square or NaN; a product of two such values keeps
            # the sign rule (-0.0 times anything is -0.0 or NaN).
            if same_pure_read(a, b): return True
            return never_negative(a, nonnegative_bindings) and never_negative(b, nonnegative_bindings)
        if node.value == "+":
            # The sum of two values at or above -0.0 is +0.0, -0.0, above, or NaN.
            return never_negative(a, nonnegative_bindings) and never_negative(b, nonnegative_bindings)
    return False


def record_binding(bind_node, nonnegative_bindings):
    """Add an immutable float local to the set when its initializer qualifies."""
    if bind_node.attrs.get("mutable") or not bind_node.children: return
    binding = bind_node.attrs.get("binding")
    if binding is None or not is_float(bind_node): return
    if never_negative(bind_node.children[0], nonnegative_bindings):
        nonnegative_bindings.add(binding)
