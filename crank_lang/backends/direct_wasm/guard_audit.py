"""Replay the source of each new Direct Wasm guard fact before using it."""

from crank_lang.frontend.frontend import constant_integer
from crank_lang.ir import bounds_audit, guard_validation, normalized_guards, pass_verify
from crank_lang.ir.bounds_facts import index_key, length_view


def _literal(node):
    if node.kind == "literal" and type(node.value) is int and node.value >= 0:
        return node.value
    return None


def _checked_reads(root, false_edge):
    """Only unconditional reads or every disjunct of a failed OR have executed."""
    pending = [(root, false_edge)]
    while pending:
        item, failed = pending.pop()
        if item.kind == "index":
            view, index = item.children
            if view.kind == index.kind == "name" and index_key(index) is not None:
                yield view.attrs.get("binding"), index_key(index), 0
        elif item.kind == "binary":
            if failed and item.value == "or":
                pending.extend((child, True) for child in item.children)
            else:
                children = item.children[:1] if item.value in {"and", "or"} else item.children
                pending.extend((child, False) for child in children)
        elif item.kind == "cast" or (item.kind == "prefix" and item.value in {"-", "!", "not"}):
            pending.append((item.children[0], False))


def checked_reads(function, statement, learned):
    if not learned:
        return
    roots = statement.children[:1] if statement.kind in {"while", "if"} else statement.children
    if learned.difference(fact for root in roots for fact in _checked_reads(root, False)):
        pass_verify.failure("bounds read dominance", function, statement,
                            "index check may not execute on every path", target="direct-wasm")
    bounds_audit.retained(function, (statement,), learned, target="direct-wasm")


def edge(emitter, condition, holds, fresh, *, prior=(), right=None):
    """Each fact needs a forced comparison or an executed check on this edge.

    Match a claim against typed operands instead of invoking the emitter's
    branch_facts, bound_facts or transitive_facts producers.
    """
    if not fresh:
        return
    function = emitter.fn.value
    nodes = (condition,) if right is None else (condition, right)
    bounds_audit.retained(function, nodes, fresh, target="direct-wasm")
    views = emitter.slice_fields
    aliases = emitter.bound_aliases

    def span(node):
        if node.kind == "name":
            return aliases.get(node.attrs.get("binding"))
        if node.kind == "binary" and node.value == "-":
            length, index = node.children
            view = length_view(length, views)
            if view is not None and index_key(index) is not None:
                return view, index_key(index)
        view = length_view(node, views)
        return (view, None) if view is not None else None

    def ordered(low, high, strict):
        # low + strict <= high. Collect the coefficient and constant in
        # low independently of which side of a checked sum names the index.
        offset = normalized_guards.offset_index(low, index_key)
        if offset and not guard_validation.valid_offset(low, *offset):
            offset = None
        minimum = offset[1] if offset else (_literal(low) or 0)
        high_key = index_key(high)
        if high_key is not None:
            yield ("lower", minimum + strict), high_key, 0
            if offset:
                for fact in prior:
                    if len(fact) == 3 and not isinstance(fact[0], tuple) and fact[1] == high_key:
                        yield fact[0], offset[0], fact[2] + minimum + strict
        if offset and _literal(high) is not None:
            yield ("limit", high.value + 1 - minimum - strict), offset[0], 0
        upper = span(high)
        if upper is None:
            return
        view, deducted = upper
        if deducted is None:
            lower = span(low)
            if lower and lower[1] is None:
                yield ("covers", view), lower[0], 0
            if _literal(low) is not None:
                yield ("atleast", minimum + strict), view, 0
        elif _literal(low) is not None:
            yield view, deducted, minimum + strict - 1
        if offset:
            fact = (view, offset[0], minimum + strict - 1)
            yield fact if deducted is None else (*fact, deducted)

    claims = set(fresh)
    if not holds:
        claims.difference_update(_checked_reads(condition, True))
    for candidate in normalized_guards.comparisons(condition, holds):
        if not guard_validation.valid_comparison(condition, holds, *candidate):
            claims.discard(guard_validation.signed_endpoint(condition, holds, *candidate))
            continue
        item, truth, left, relation, right_operand = candidate
        if truth and "index_floor" in item.attrs:
            binding = index_key(left)
            declaration = emitter.audited_bound_declarations.get(binding)
            if declaration and declaration.attrs.get("loop_index"):
                claims.discard((("lower", constant_integer(declaration.children[0])), binding, 0))
        if relation in {"<", "<=", "=="}:
            claims.difference_update(ordered(left, right_operand, int(relation == "<")))
            if relation == "==":
                claims.difference_update(ordered(right_operand, left, 0))
        elif relation == "!=":
            for a, b in ((left, right_operand), (right_operand, left)):
                source = span(a)
                if _literal(b) == 0 and source and source[1] is None:
                    claims.discard((("atleast", 1), source[0], 0))
    if claims:
        pass_verify.failure("bounds edge validation", function, condition,
                            "bounds fact has no supporting comparison on this edge", target="direct-wasm")


def alias_source(emitter, declaration, claim):
    """Match the exact length and optional subtrahend in an immutable copy."""
    attrs = declaration.attrs
    if (declaration.kind == "bind" and declaration.children and attrs.get("binding") is not None
            and attrs["binding"] not in emitter.address_taken and not attrs.get("mutable")
            and not attrs.get("borrow_alias") and getattr(attrs.get("resolved"), "name", None) == "usize"):
        value = declaration.children[0]
        if value.kind == "name":
            if claim[1] is None and emitter.bound_aliases.get(value.attrs.get("binding")) == claim:
                return
        elif value.kind == "binary" and value.value == "-":
            length, index = value.children
            if (index.kind == "name" and claim[1] is not None and claim[1] == index_key(index)
                    and claim[0] in emitter.slice_fields and claim[0] == length_view(length, emitter.slice_fields)):
                return
        elif claim[0] in emitter.slice_fields and claim == (length_view(value, emitter.slice_fields), None):
            return
    pass_verify.failure("bounds length alias", emitter.fn.value, declaration,
                        "alias does not copy the claimed length or span", target="direct-wasm")


def retained_aliases(emitter, statement):
    # A cached length minus an index requires equality, so check both
    # directions even for a step that preserves an ordinary upper bound.
    facts = {(("atmost", index), index, 0) for _, index in emitter.bound_aliases.values() if index is not None}
    bounds_audit.retained(emitter.fn.value, (statement,), facts, target="direct-wasm")
