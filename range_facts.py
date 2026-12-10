"""Range facts: which slice indexes a statement proves below the length.

Shared by the native C and direct Wasm emitters. A fact is a binding triple
(slice, index, k) meaning index + k < slice.len; see bound_facts.
"""
from liveness import expression_children


def address_taken_bindings(fn, ir):
    """Find named places whose address is requested anywhere in this function."""
    taken = set()
    pending = list(fn.children)
    while pending:
        node = pending.pop()
        if node.kind == "prefix" and node.value in {"mut", "move", "ref"}:
            target = node.children[0]
            if target.kind == "name" and "binding" in target.attrs:
                taken.add(target.attrs["binding"])
        if node.kind == "call":
            callee, args = ir.call_parts(node)
            function = ir.functions.get(callee)
            if function is not None:
                for parameter, argument in zip(function.attrs['params'], args):
                    if parameter.attrs.get('readonly') and argument.kind == 'name' and 'binding' in argument.attrs:
                        taken.add(argument.attrs['binding'])
        pending.extend(expression_children(node))
        pending.extend(node.attrs.get("body", ()))
        pending.extend(node.attrs.get("else", ()))
    return taken


def bound_facts(node, slice_fields, aliases=None, holds=True):
    """(slice, index, k) binding triples where `node` proves `index + k < slice.len`.

    `node` is taken as true, or as false when `holds` is off. Only
    comparisons of `i` or `i + k` with `s.len`, and of `k` with `s.len - i`
    (or a let bound to it, in `aliases`), count, with `i` a usize and `s` a
    cached stable view whose length cannot change in the function. Every
    operand is a checked usize, so a comparison that evaluated at all compares
    the exact values. A fact is dropped when `node` uses its index as
    anything but a plain read, since that use may run after the comparison.
    """
    aliases = aliases or {}

    def usize_name(item):
        return item.kind == "name" and "binding" in item.attrs and item.attrs["resolved"].name == "usize"

    def literal(item):
        return item.value if item.kind == "literal" and isinstance(item.value, int) and item.value >= 0 else None

    def view_length(item):
        return (item.kind == "member" and item.value == "len" and item.children[0].kind == "name"
                and item.children[0].attrs.get("binding") in slice_fields)

    def offset_index(item):
        # `i` or `i + k` as (binding, k).
        if usize_name(item):
            return item.attrs["binding"], 0
        if item.kind == "binary" and item.value == "+":
            left, right = item.children
            if usize_name(left) and literal(right) is not None:
                return left.attrs["binding"], literal(right)
            if usize_name(right) and literal(left) is not None:
                return right.attrs["binding"], literal(left)
        return None

    def remaining(item):
        # `s.len - i` or a let bound to it, as (slice, index).
        if item.kind == "name" and item.attrs.get("binding") in aliases:
            return aliases[item.attrs["binding"]]
        if item.kind == "binary" and item.value == "-" and view_length(item.children[0]) and usize_name(item.children[1]):
            return item.children[0].children[0].attrs["binding"], item.children[1].attrs["binding"]
        return None

    def compare(low, high, strict):
        # `low < high` (strict) or `low <= high`.
        slack = 0 if strict else 1
        index = offset_index(low)
        if index is not None and view_length(high):
            # `i <= s.len` gives k = -1: `s[i - 1]` is below the length.
            return {(high.children[0].attrs["binding"], index[0], index[1] - slack)}
        found = set()
        if usize_name(high):
            # `L < i` with L unsigned: i is at least L + 1.
            floor = literal(low)
            if floor is None and index is not None:
                # `j + k < i` with j unsigned: i is at least k + 1.
                floor = index[1]
            if floor is None and low.attrs.get("resolved") is not None and low.attrs["resolved"].name == "usize":
                floor = 0
            if floor is not None and floor + (1 if strict else 0) > 0:
                found.add((("lower", floor + (1 if strict else 0)), high.attrs["binding"], 0))
        if index is not None and literal(high) is not None and literal(high) + slack > index[1]:
            # `i + k < L` bounds `i` itself: a fixed array of at least that
            # many elements needs no check (see proven_array_index).
            return found | {(("limit", literal(high) + slack - index[1]), index[0], 0)}
        span = remaining(high)
        if span is not None and literal(low) is not None and literal(low) >= slack:
            return found | {(span[0], span[1], literal(low) - slack)}
        if span is not None and index is not None:
            # `j + k < s.len - i` as (s, j, k, i): j + i + k < s.len, which
            # also gives j + k < s.len since i is unsigned.
            return found | {(span[0], index[0], index[1] - slack, span[1])}
        return found

    facts = set()
    pending = [node]
    while pending:
        item = pending.pop()
        if item.kind != "binary":
            continue
        if item.value == ("and" if holds else "or"):
            pending.extend(item.children)
            continue
        left, right = item.children
        relation = item.value if holds else {"<": ">=", ">": "<=", "<=": ">", ">=": "<"}.get(item.value)
        if relation == "<":
            facts |= compare(left, right, True)
        elif relation == ">":
            facts |= compare(right, left, True)
        elif relation == "<=":
            facts |= compare(left, right, False)
        elif relation == ">=":
            facts |= compare(right, left, False)
    # A later operand of the same condition may still move the index.
    return {fact for fact in facts if not may_write(node, fact[1])
            and not (len(fact) > 3 and may_write(node, fact[3]))}


def length_bind(node, slice_fields, proven):
    """(slice, index, k) when `node` sets i to `s.len` (k = -1) over a stable
    view, or to `a + b` under a fact `a + b + k < s.len`."""
    if node.kind == "bind" and node.children and "binding" in node.attrs:
        target, value = node.attrs["binding"], node.children[0]
    elif (node.kind == "assign" and node.value == "=" and node.children[0].kind == "name"
          and "binding" in node.children[0].attrs):
        target, value = node.children[0].attrs["binding"], node.children[1]
    else:
        return None
    if (value.kind == "member" and value.value == "len" and value.children[0].kind == "name"
            and value.children[0].attrs.get("binding") in slice_fields):
        return value.children[0].attrs["binding"], target, -1
    if (value.kind == "binary" and value.value == "+"
            and all(item.kind == "name" and "binding" in item.attrs for item in value.children)):
        left, right = (item.attrs["binding"] for item in value.children)
        for fact in proven:
            if len(fact) > 3 and {fact[1], fact[3]} == {left, right} and target not in {left, right}:
                return fact[0], target, fact[2]
    return None


def remaining_alias(node, slice_fields):
    """(slice, index) when `node` is `let r = s.len - i` over a stable view."""
    if node.kind != "bind" or node.attrs.get("mutable") or not node.children:
        return None
    value = node.children[0]
    if not (value.kind == "binary" and value.value == "-"):
        return None
    length, index = value.children
    if (length.kind == "member" and length.value == "len" and length.children[0].kind == "name"
            and length.children[0].attrs.get("binding") in slice_fields
            and index.kind == "name" and "binding" in index.attrs and index.attrs["resolved"].name == "usize"):
        return length.children[0].attrs["binding"], index.attrs["binding"]
    return None


def sure_indexes(statement):
    """Ids of `s[i]` reads the statement evaluates on every path before its body.

    Only a usize name indexing a named view counts, reached through operators
    that always evaluate their operands (the left side alone of and/or), and
    only when no part of the evaluated expression may write the index."""
    roots = statement.children[:1] if statement.kind in {"if", "while"} else (
        statement.children if statement.kind in {"bind", "assign", "expr", "return"} else ())
    found, pending = set(), list(roots)
    while pending:
        item = pending.pop()
        if item.kind == "index":
            source, index = item.children
            if (source.kind == "name" and "binding" in source.attrs and index.kind == "name"
                    and "binding" in index.attrs and index.attrs["resolved"].name == "usize"
                    and not any(may_write(root, index.attrs["binding"]) for root in roots)):
                found.add(id(item))
        elif item.kind == "binary":
            pending.extend(item.children[:1] if item.value in {"and", "or"} else item.children)
        elif item.kind == "cast" or (item.kind == "prefix" and item.value in {"-", "!", "not"}):
            pending.extend(item.children)
    return found


def refuted_indexes(condition, statement, slice_fields):
    """(slice, index, 0) facts that hold once `condition` evaluated to false.

    A false `a or b or c` evaluated every disjunct, so an index check that a
    disjunct always runs has passed. Only a usize name indexing a stable view
    counts, and only when the statement cannot write the index."""
    disjuncts, pending = [], [condition]
    while pending:
        item = pending.pop()
        if item.kind == "binary" and item.value == "or":
            pending.extend(item.children)
        else:
            disjuncts.append(item)
    facts = set()
    while disjuncts:
        item = disjuncts.pop()
        if item.kind == "index":
            source, index = item.children
            if (source.kind == "name" and source.attrs.get("binding") in slice_fields and index.kind == "name"
                    and "binding" in index.attrs and index.attrs["resolved"].name == "usize"
                    and not may_write(statement, index.attrs["binding"])):
                facts.add((source.attrs["binding"], index.attrs["binding"], 0))
        elif item.kind == "binary":
            disjuncts.extend(item.children[:1] if item.value in {"and", "or"} else item.children)
        elif item.kind == "cast" or (item.kind == "prefix" and item.value in {"-", "!", "not"}):
            disjuncts.extend(item.children)
    return facts


def may_write(node, binding):
    """Whether `binding` appears anywhere other than as a plain read.

    Reads are an index operand or a binary operand; every other use (an
    assignment target, a call argument, a borrow) may change it.
    """
    pending = [(node, None)]
    while pending:
        item, parent = pending.pop()
        if item.kind == "name" and item.attrs.get("binding") == binding:
            if not (parent is not None and parent.kind in {"index", "binary"}
                    and (parent.kind != "index" or parent.children[1] is item)):
                return True
        pending.extend((child, item) for child in expression_children(item))
        pending.extend((child, item) for child in item.attrs.get("body", ()))
        pending.extend((child, item) for child in item.attrs.get("else", ()))
    return False


def only_decreases(node, binding):
    """Whether every use of `binding` in `node` is a plain read or `binding -= x`.

    A usize subtraction is checked, so it either lowers the value or traps:
    an upper bound `binding + k < len` survives it.
    """
    pending = [(node, None)]
    while pending:
        item, parent = pending.pop()
        if item.kind == "name" and item.attrs.get("binding") == binding:
            decrement = (parent is not None and parent.kind == "assign" and parent.value == "-="
                         and parent.children[0] is item and item.attrs["resolved"].name == "usize")
            if not decrement and not (parent is not None and parent.kind in {"index", "binary"}
                                      and (parent.kind != "index" or parent.children[1] is item)):
                return False
        pending.extend((child, item) for child in expression_children(item))
        pending.extend((child, item) for child in item.attrs.get("body", ()))
        pending.extend((child, item) for child in item.attrs.get("else", ()))
    return True


def descriptor_untouched(fn, binding):
    """Whether every use of slice `binding` is an element access or `.len`."""
    pending = [(node, None) for node in fn.children]
    while pending:
        item, parent = pending.pop()
        if item.kind == "name" and item.attrs.get("binding") == binding:
            if not (parent is not None and parent.children and parent.children[0] is item
                    and (parent.kind == "index" or (parent.kind == "member" and parent.value == "len"))):
                return False
        pending.extend((child, item) for child in expression_children(item))
        pending.extend((child, item) for child in item.attrs.get("body", ()))
        pending.extend((child, item) for child in item.attrs.get("else", ()))
    return True


def upper_fact(fact):
    """A fact `index + k < bound`, which a decreasing index keeps."""
    return not (isinstance(fact[0], tuple) and fact[0][0] == "lower")
