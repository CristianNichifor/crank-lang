"""Audit selected accumulator omissions by replaying the guarded updates."""
from operator import add, sub, mul, eq, gt, ge

from crank_lang.integer_types import INTEGER_RANGES
from crank_lang.ir.pass_verify import failure, nodes


def _key(node):
    if node.kind == "name":
        return node.attrs.get("binding")
    if node.kind == "index" and all(c.kind == "name" for c in node.children):
        return tuple(_key(c) for c in node.children)


def _literal(node):
    if node.kind == "literal" and type(node.value) is int:
        return node.value


def _parts(node, connective):
    if node.kind == "binary" and node.value == connective:
        for child in node.children:
            yield from _parts(child, connective)
    else:
        yield node


def _restrict(node, limits, *, negate=False, params=None):
    if node.kind != "binary" or node.value not in {"<", "<=", ">", ">=", "=="}:
        return False
    operand, constant = node.children
    op = node.value
    if _literal(operand) is not None:
        operand, constant = constant, operand
        op = op.translate(str.maketrans("<>", "><"))
    n = _literal(constant)
    if params is not None:
        operand = params.get(_key(operand))
    if n is None or operand is None:
        return False
    key = _key(operand)
    if key is None:
        return _literal(operand) is not None
    if negate:
        if op == "==":
            return True
        op = {"<": ">=", "<=": ">", ">": "<=", ">=": "<"}[op]
    bounds = INTEGER_RANGES.get(operand.attrs["resolved"].name)
    if bounds is None:
        return False
    lo, hi = limits.get(key, bounds)
    if op in ("<", "<=", "=="):
        hi = min(hi, n - (op == "<"))
    if op in (">", ">=", "=="):
        lo = max(lo, n + (op == ">"))
    limits[key] = lo, hi
    return True


def _condition(ir, condition, limits):
    for term in _parts(condition, "and"):
        if term.kind != "call":
            if any(n.kind == "call" for n in nodes([term])):
                return False
            _restrict(term, limits)
            continue
        name, args = ir.call_parts(term)
        fn = ir.functions.get(name)
        if not fn or len(fn.children) != 1 or fn.children[0].kind != "return":
            return False
        params = fn.attrs["params"]
        if any(p.attrs.get("mutable") or p.attrs.get("readonly") for p in params):
            return False
        if any(n.kind == "call" for n in nodes(args)):
            return False
        mapping = {p.attrs["binding"]: a for p, a in zip(params, args, strict=True)}
        if not all(_restrict(t, limits, params=mapping)
                   for t in _parts(fn.children[0].children[0], "and")):
            return False
    return True


def _range(node, limits):
    bounds = INTEGER_RANGES.get(node.attrs["resolved"].name)
    if bounds is None:
        return None
    if _literal(node) is not None:
        return node.value, node.value
    if _key(node) is not None:
        return limits.get(_key(node), bounds)
    if node.kind == "cast":
        child = _range(node.children[0], limits)
        if child is not None:
            lo, hi = max(bounds[0], child[0]), min(bounds[1], child[1])
            if lo <= hi:
                return lo, hi
    if node.kind == "binary" and node.value in ("+", "-", "*"):
        a, b = (_range(c, limits) for c in node.children)
        if a is not None and b is not None:
            op = {"+": add, "-": sub, "*": mul}[node.value]
            results = [op(x, y) for x in a for y in b]
            if bounds[0] <= min(results) and max(results) <= bounds[1]:
                return min(results), max(results)


def _writes(node):
    for item in nodes([node]):
        if item.kind == "assign" or item.kind == "prefix" and item.value in ("mut", "move"):
            yield _key(item.children[0]), item


def _turns(term, entry, writes, suffix):
    """Run a unit counter until its exact exit test holds, with a fixed audit budget."""
    if term.kind != "binary" or term.value not in ("==", ">", ">="):
        return
    measured, stop = term.children
    if _literal(stop) is None:
        return
    if measured.kind == "binary" and measured.value == "-":
        counter, snapshot = map(_key, measured.children)
        if (not all(c.kind == "name" for c in measured.children) or snapshot not in entry
                or entry[snapshot].kind != "bind" or entry[snapshot].attrs.get("mutable")
                or _key(entry[snapshot].children[0]) != counter or snapshot in writes):
            return
        start = 0
    elif measured.kind == "name":
        counter = _key(measured)
        start = _literal(entry[counter].children[-1]) if counter in entry else None
    else:
        return
    changes = writes.get(counter, [])
    if start is None or len(changes) != 1:
        return
    step = changes[0]
    if (step.kind != "assign" or step.value != "+=" or _literal(step.children[1]) != 1
            or not any(stmt is step for stmt in suffix)):
        return
    test = {"==": eq, ">": gt, ">=": ge}[term.value]
    for count in range(257):
        if test(start + count, stop.value):
            return count


def _audit_loop(ir, loop, entry, outstanding):
    body = loop.attrs["body"]
    limits, writes = {}, {}
    if not _condition(ir, loop.children[0], limits) or any(n.kind == "continue" for n in nodes(body)):
        return
    for target, change in _writes(loop):
        writes.setdefault(target, []).append(change)
    exits = []
    for i, stmt in enumerate(body):
        if (stmt.kind == "if" and not stmt.attrs.get("else") and stmt.attrs.get("body")
                and stmt.attrs["body"][-1].kind in ("break", "return")):
            if any(n.kind == "call" for n in nodes(stmt.children)):
                return
            exits.extend(_parts(stmt.children[0], "or"))
            continue
        if stmt.kind == "bind" and not stmt.attrs.get("mutable") and _key(stmt.children[0]) is not None:
            continue
        if (stmt.kind != "assign" or stmt.value != "=" or stmt.children[0].kind != "name"
                or any(n.kind == "call" for n in nodes([stmt]))):
            return
        target, expr = stmt.children
        key = _key(target)
        for test in exits:
            _restrict(test, limits, negate=True)
        if any(key in (k if isinstance(k, tuple) else (k,)) for k in limits):
            return
        selected = outstanding.intersection(
            id(n) for n in nodes([expr]) if n.kind == "binary" and n.value in ("+", "-", "*"))
        if not selected or len(writes.get(key, [])) != 1 or key not in entry:
            continue
        counts = [_turns(test, entry, writes, body[i + 1:]) for test in exits]
        rounds = min((n for n in counts if n is not None), default=0)
        if not rounds:
            continue
        value = _range(entry[key].children[-1], {})
        for _ in range(rounds):
            if value is None:
                break
            value = _range(expr, {**limits, key: value})
        if value is not None:
            outstanding.difference_update(selected)


def verify(ir, functions, selected):
    """Propagate reaching initializers forward, invalidating snapshots on writes."""
    outstanding = set(selected)

    def visit(body, state):
        for stmt in body:
            if stmt.kind == "while":
                _audit_loop(ir, stmt, state, outstanding)
            if stmt.kind == "if":
                writes = {k for c in stmt.children for k, _ in _writes(c)}
                branch = {k: v for k, v in state.items() if k not in writes and _key(v.children[-1]) not in writes}
                for arm in ("body", "else"):
                    visit(stmt.attrs.get(arm, ()), branch.copy())
            changed = {key for key, _ in _writes(stmt)}
            if changed:
                state = {k: v for k, v in state.items() if k not in changed and _key(v.children[-1]) not in changed}
            if stmt.kind == "bind":
                state[stmt.attrs["binding"]] = stmt
            elif stmt.kind == "assign" and stmt.value == "=":
                state[_key(stmt.children[0])] = stmt
            if stmt.kind != "if":
                for arm in ("body", "else"):
                    visit(stmt.attrs.get(arm, ()), {})

    for fn in functions:
        chosen = [node for node in nodes(fn.children) if id(node) in outstanding]
        if chosen:
            visit(fn.children, {})
            for node in chosen:
                if id(node) in outstanding:
                    failure("accumulator verification", fn.value, node, "unproved bounded-loop arithmetic")
    if outstanding:
        failure("accumulator verification", "<module>", None, "unknown accumulator operation")
