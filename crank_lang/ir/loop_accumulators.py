"""Accumulators of bounded loops, shared by every backend.

A `while` loop whose body runs a guard of the form `if c - b == K { exit }`
(or `c == K`, `>=`, `>`, alone or as a disjunct of the guard's `or`)
before its only write of the counter, a top-level
`c += 1`, runs every statement between the guard and that increment at most
K - e0 times per entry, where e0 is the guard's value at entry: `c`'s
literal initializer, or 0 when `b` is an immutable copy of `c` taken
with no write of `c` since. An accumulator statement `x = f(x)` there,
the only write of `x` in the loop, then takes at most that many steps
from `x`'s value at entry. Interval arithmetic over those steps bounds
every `+`, `-` and `*` of `f`; when each stays inside its type the
operation cannot overflow and is emitted without its check.

Ranges of other operands come from literals, casts and the loop condition:
a conjunct comparing a local or an index `v[i]` with a literal, or a call
of a predicate whose body is one `return` of such comparisons on its
parameters. The facts hold at the update because everything before it in
the body is a call-free exit guard or an immutable integer read. The disjuncts beside the counter's
comparison are false past its guard, which narrows what they compare the
other way. Everything here is target-neutral; the
interpreter keeps its checks, which can never fail.
"""
from crank_lang.integer_types import INTEGER_RANGES
from crank_lang.ir.bounds_facts import may_write

NONE = frozenset()
ARITHMETIC = frozenset({"+", "-", "*"})
EXITS = frozenset({"return", "break"})
# Comparison with the literal on the right; a literal on the left mirrors it.
MIRROR = {"<": ">", "<=": ">=", ">": "<", ">=": "<=", "==": "=="}
# More steps than this cannot fit any 64-bit accumulator that grows.
MAX_STEPS = 256


def _bounds(node):
    ty = node.attrs.get("resolved")
    if ty is None or ty.args or ty.elem is not None: return None
    return INTEGER_RANGES.get(ty.name)


def _literal(node):
    return node.value if node.kind == "literal" and type(node.value) is int else None


def _key(node):
    """A local name keys by binding; `v[i]` of two locals by both bindings."""
    if node.kind == "name" and node.attrs.get("binding") is not None:
        return node.attrs["binding"]
    if node.kind == "index" and len(node.children) == 2 and all(
            child.kind == "name" and child.attrs.get("binding") is not None for child in node.children):
        view = node.children[0].attrs.get("resolved")
        if view is not None and view.name in {"slice", "array"}:
            return ("index",) + tuple(child.attrs["binding"] for child in node.children)
    return None


def _key_bindings(key):
    return key[1:] if isinstance(key, tuple) else (key,)


def _meet(facts, key, low, high):
    old_low, old_high = facts.get(key, (low, high))
    facts[key] = max(low, old_low), min(high, old_high)


def _comparison(node, facts, rename):
    if node.kind != "binary" or node.value not in MIRROR: return False
    left, right = node.children
    op = node.value
    if _literal(left) is not None: left, right, op = right, left, MIRROR[op]
    value = _literal(right)
    key = _key(left)
    if value is None or key is None or _bounds(left) is None: return False
    key = rename(key)
    if key is None: return True
    low, high = _bounds(left)
    bound = {"<": (low, value - 1), "<=": (low, value), ">": (value + 1, high),
             ">=": (value, high), "==": (value, value)}[op]
    _meet(facts, key, *bound)
    return True


def _conjuncts(node):
    if node.kind == "binary" and node.value == "and":
        for child in node.children: yield from _conjuncts(child)
    else:
        yield node


def _disjuncts(node):
    if node.kind == "binary" and node.value == "or":
        for child in node.children: yield from _disjuncts(child)
    else:
        yield node


def _refuted(node, facts):
    """Meet into facts what holds when the comparison `node` is false."""
    if node.kind != "binary" or node.value not in MIRROR or node.value == "==": return
    left, right = node.children
    op = node.value
    if _literal(left) is not None: left, right, op = right, left, MIRROR[op]
    value = _literal(right)
    key = _key(left)
    if value is None or key is None or _bounds(left) is None: return
    low, high = _bounds(left)
    _meet(facts, key, *{"<": (value, high), "<=": (value + 1, high), ">": (low, value), ">=": (low, value - 1)}[op])


def is_comparison(fn):
    """Whether a true call gives its arguments facts: the body is one `return` of comparisons."""
    if len(fn.children) != 1 or fn.children[0].kind != "return" or len(fn.children[0].children) != 1: return False
    params = fn.attrs.get("params", ())
    if any(p.attrs.get("mutable") or p.attrs.get("readonly") for p in params): return False
    own = {p.attrs["binding"] for p in params}
    through = lambda key: key if not isinstance(key, tuple) and key in own else None
    return all(_comparison(item, {}, through) for item in _conjuncts(fn.children[0].children[0]))


def _predicate_facts(call, facts, functions, call_parts, rename):
    """Facts a true call of a one-return comparison predicate gives its arguments."""
    callee = call.children[0]
    if callee.kind != "name" or "enum_constructor" in call.attrs: return False
    name, args = call_parts(call)
    fn = functions.get(name)
    if fn is None or len(fn.children) != 1 or fn.children[0].kind != "return": return False
    params = fn.attrs.get("params", ())
    if len(params) != len(args) or any(p.attrs.get("mutable") or p.attrs.get("readonly") for p in params): return False
    keys = {p.attrs["binding"]: _key(arg) for p, arg in zip(params, args)}
    if any(arg.kind not in {"name", "index", "literal"} or _calls(arg) for arg in args): return False
    returned = fn.children[0].children
    if len(returned) != 1: return False
    def through(key):
        # A parameter maps to its argument; any other name is the callee's own.
        if isinstance(key, tuple) or key not in keys: return None
        return rename(keys[key]) if keys[key] is not None else None
    return all(_comparison(item, facts, through) for item in _conjuncts(returned[0]))


def condition_ranges(condition, functions, call_parts):
    """Ranges that hold when `condition` is true, or None if it may write."""
    facts = {}
    for item in _conjuncts(condition):
        if item.kind == "call":
            if not _predicate_facts(item, facts, functions, call_parts, lambda key: key): return None
        elif _calls(item):
            return None
        else:
            _comparison(item, facts, lambda key: key)
    return facts


def _calls(node):
    pending = [node]
    while pending:
        item = pending.pop()
        if item.kind == "call": return True
        pending.extend(item.children)
        pending.extend(item.attrs.get("body", ()))
        pending.extend(item.attrs.get("else", ()))
    return False


def _walk(node):
    pending = [node]
    while pending:
        item = pending.pop()
        yield item
        pending.extend(item.children)
        pending.extend(item.attrs.get("body", ()))
        pending.extend(item.attrs.get("else", ()))


def _exits(block):
    """Whether `block` always leaves the loop it sits in directly."""
    return bool(block) and block[-1].kind in EXITS


def _entry_statement(frames, binding, kind_ok):
    """The statement that last set `binding` before the loop, scanning back.

    `frames` holds (block, index, owner) from the function body inward.
    Returns the found statement, or None when something between may write
    `binding` or an enclosing loop sits in between."""
    for block, index, owner in reversed(frames):
        for statement in reversed(block[:index]):
            if kind_ok(statement): return statement
            if may_write(statement, binding): return None
        if owner is None or owner.kind != "if": return None
        if owner.children and may_write(owner.children[0], binding): return None
    return None


def _sets(binding):
    def match(statement):
        if statement.kind == "bind":
            return statement.attrs.get("binding") == binding
        return (statement.kind == "assign" and statement.value == "=" and statement.children[0].kind == "name"
                and statement.children[0].attrs.get("binding") == binding)
    return match


def _guard_bounds(statement):
    """Each way `statement` exits once a counter reaches a stop.

    Yields (counter, base or None, stop, exact, others): the guard's condition is
    the counter's comparison or a disjunction holding it, exact tells an `==`,
    and others are the disjuncts beside it, all false wherever the guard passes."""
    if statement.kind != "if" or statement.attrs.get("else") or not _exits(statement.attrs.get("body", ())):
        return
    parts = list(_disjuncts(statement.children[0]))
    for at, part in enumerate(parts):
        bound = _counter_bound(part)
        if bound is not None: yield (*bound, part.value == "==", parts[:at] + parts[at + 1:])


def _counter_bound(condition):
    """(counter, base or None, stop) when `condition` is true once the counter reaches stop."""
    if condition.kind != "binary" or condition.value not in {"==", ">=", ">"}: return None
    measured, limit = condition.children
    stop = _literal(limit)
    if stop is None: return None
    if condition.value == ">": stop += 1
    if measured.kind == "name" and _bounds(measured) is not None:
        return measured.attrs.get("binding"), None, stop
    if (measured.kind == "binary" and measured.value == "-" and _bounds(measured) is not None
            and all(child.kind == "name" and child.attrs.get("binding") is not None for child in measured.children)):
        counter, base = (child.attrs["binding"] for child in measured.children)
        return counter, base, stop
    return None


def _increment(statement, counter):
    return (statement.kind == "assign" and statement.value == "+=" and statement.children[0].kind == "name"
            and statement.children[0].attrs.get("binding") == counter and _literal(statement.children[1]) == 1)


def _entry_value(frames, counter, base):
    """The guard's measured value when the loop is entered, or None."""
    if base is None:
        found = _entry_statement(frames, counter, _sets(counter))
        return _literal(found.children[-1]) if found is not None else None
    found = _entry_statement(frames, counter, _sets(base))
    if found is None or found.kind != "bind" or found.attrs.get("mutable"): return None
    init = found.children[-1]
    return 0 if init.kind == "name" and init.attrs.get("binding") == counter else None


def _range(node, facts, proven):
    """Inclusive range of an integer expression, recording exact operations.

    Returns None when an operation may leave its type."""
    bounds = _bounds(node)
    if bounds is None: return None
    if _literal(node) is not None: return node.value, node.value
    key = _key(node)
    if key is not None: return facts.get(key, bounds)
    if node.kind == "cast" and len(node.children) == 1:
        inner = _range(node.children[0], facts, proven)
        if inner is None: return None
        low, high = max(inner[0], bounds[0]), min(inner[1], bounds[1])
        return (low, high) if low <= high else None
    if node.kind == "binary" and node.value in ARITHMETIC:
        a, b = (_range(child, facts, proven) for child in node.children)
        if a is None or b is None: return None
        if node.value == "+": low, high = a[0] + b[0], a[1] + b[1]
        elif node.value == "-": low, high = a[0] - b[1], a[1] - b[0]
        else:
            products = [x * y for x in a for y in b]
            low, high = min(products), max(products)
        if low < bounds[0] or high > bounds[1]: return None
        proven.add(id(node))
        return low, high
    return None


def _accumulator(statement):
    if (statement.kind == "assign" and statement.value == "=" and statement.children[0].kind == "name"
            and _bounds(statement.children[0]) is not None and not _calls(statement.children[1])):
        return statement.children[0].attrs.get("binding")
    return None


def _step_bound(loop, frames, body, bound):
    """(steps, index of the increment) when `bound` limits the turns of the loop, else None."""
    counter, base, stop, exact, _ = bound
    writers = [i for i, statement in enumerate(body) if may_write(statement, counter)]
    if len(writers) != 1 or not _increment(body[writers[0]], counter) or may_write(loop.children[0], counter):
        return None
    if base is not None and any(may_write(statement, base) for statement in body): return None
    start = _entry_value(frames, counter, base)
    if start is None or (start > stop and exact): return None
    steps = max(0, stop - start)
    return None if steps > MAX_STEPS else (steps, writers[0])


def _loop_operations(loop, frames, functions, call_parts):
    body = loop.attrs.get("body", ())
    facts = condition_ranges(loop.children[0], functions, call_parts)
    if facts is None or any(item.kind == "continue" for statement in body for item in _walk(statement)):
        return NONE
    found = set()
    for g, guard in enumerate(body):
        # A scalar copy or indexed read can trap but cannot change a local.
        # Subsequent comparisons constrain the fresh binding only.
        if (guard.kind == "bind" and not guard.attrs.get("mutable") and len(guard.children) == 1
                and _key(guard.children[0]) is not None and _bounds(guard.children[0]) is not None):
            continue
        bounds = list(_guard_bounds(guard))
        if not bounds:
            if guard.kind == "if" and not guard.attrs.get("else") and _exits(guard.attrs.get("body", ())) \
                    and not _calls(guard.children[0]):
                continue
            break
        if _calls(guard.children[0]): break
        limited = next(((bound, limit) for bound in bounds
                        for limit in [_step_bound(loop, frames, body, bound)] if limit is not None), None)
        if limited is None:
            # A disjunction that limits no counter is one more exit guard.
            if guard.children[0].value == "or": continue
            break
        (_, _, _, _, others), (steps, increment) = limited
        # Past the guard every other disjunct is false, up to a write of what it compares.
        facts = dict(facts)
        for other in others: _refuted(other, facts)
        for u in range(g + 1, increment):
            statement = body[u]
            target = _accumulator(statement)
            if target is None: break
            # Past a write of what the condition limits, its limits hold no more.
            if any(target in _key_bindings(key) for key in facts): break
            if may_write(loop.children[0], target) or any(
                    may_write(other, target) for other in body if other is not statement):
                continue
            entry = _entry_statement(frames, target, _sets(target))
            current = None if entry is None else _range(entry.children[-1], {}, set())
            if current is None: continue
            proven = set()
            for _ in range(steps):
                current = _range(statement.children[1], {**facts, target: current}, proven)
                if current is None: break
            if current is not None: found |= proven
        break
    return frozenset(found)


def bounded_accumulator_operations(fn, functions, call_parts):
    """Ids of the `+`, `-` and `*` nodes of `fn` that a bounded loop proves exact.

    `functions` maps a callee name to its declaration, for predicates."""
    found = set()
    pending = [(fn.children, (), None)]
    while pending:
        block, parents, owner = pending.pop()
        for index, statement in enumerate(block):
            frames = parents + ((block, index, owner),)
            if statement.kind == "while":
                found |= _loop_operations(statement, frames, functions, call_parts)
            for name in ("body", "else"):
                inner = statement.attrs.get(name)
                if inner: pending.append((inner, frames, statement))
    return frozenset(found)


def module_bounded_accumulator_operations(functions, call_parts):
    """Every proven operation of a lowered module, for emitters that inline."""
    found = set()
    for fn in functions.values(): found |= bounded_accumulator_operations(fn, functions, call_parts)
    return frozenset(found)
