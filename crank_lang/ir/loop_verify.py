"""Read-only replay of range latches and unchecked integer increments."""
from crank_lang.frontend.frontend import BOOL, Ty, constant_integer, expression_children
from crank_lang.integer_types import INTEGER_TYPES
from crank_lang.ir import pass_verify


def _scope(node):
    return (node.kind == "if" and node.attrs.get("match_scope") and node.attrs.get("range_scope")
            and not node.attrs.get("else") and len(node.children) == 1
            and node.children[0].kind == "literal" and node.children[0].value is True
            and node.children[0].attrs.get("resolved") == BOOL)


def _same_limit(left, right):
    """Whether two checked limit expressions read the same value: a name, a length or a literal."""
    return (left.kind == right.kind and left.kind in ("name", "literal", "member", "cast")
            and type(left.value) is type(right.value) and left.value == right.value
            and left.attrs.get("resolved") == right.attrs.get("resolved")
            and left.attrs.get("binding") == right.attrs.get("binding")
            and len(left.children) == len(right.children)
            and all(_same_limit(a, b) for a, b in zip(left.children, right.children)))


def _last_round(leave, guard, binding):
    """An inclusive range leaves through `if i == end { break }` placed before its step."""
    if (leave.kind != "if" or leave.attrs.get("range_exit") is not True or leave.attrs.get("else")
            or leave.attrs.get("match_scope") or len(leave.children) != 1):
        return False
    test, block = leave.children[0], leave.attrs.get("body", ())
    return (test.kind == "binary" and test.value == "==" and len(test.children) == 2
            and test.attrs.get("resolved") == BOOL
            and test.children[0].kind == "name" and test.children[0].attrs.get("binding") == binding
            and _same_limit(test.children[1], guard.children[1])
            and len(block) == 1 and block[0].kind == "break" and block[0].value is None)


# Every attribute `ranges` reads off a node before it knows the node belongs
# to a range loop. A node naming none of them cannot carry or scope a proof.
_EVIDENCE = frozenset(("range_step", "step_proof", "index_floor", "loop_index", "latched",
                       "range_inclusive", "range_exit", "range_scope"))


def _survey(body):
    """Walk a function once in `pass_verify.nodes` order: its nodes, and those naming range evidence."""
    order, named = [], []
    pending = list(reversed(body))
    pop, extend, seen, unnamed = pending.pop, pending.extend, order.append, _EVIDENCE.isdisjoint
    while pending:
        node = pop()
        seen(node)
        attrs = node.attrs
        if attrs:
            if not unnamed(attrs):
                named.append(node)
            for key in ("arms", "else", "body"):
                if key in attrs:
                    extend(reversed(attrs[key]))
        # Only a call or a record literal has operands other than its children.
        if node.kind == "call" or "fields" in attrs:
            extend(reversed(expression_children(node)))
        else:
            extend(reversed(node.children))
    return order, named


def _body_evidence(loop, limit, reject, aliases):
    """A range evaluates both endpoints once, even when the body mutates a source."""
    # Specialization materializes integer parameters as typed literals.
    if limit.kind == "cast" and len(limit.children) == 1 and limit.children[0].kind == "literal":
        limit = limit.children[0]
    if limit.kind == "member" and limit.value == "len" and len(limit.children) == 1:
        limit = limit.children[0]
    if limit.kind not in ("name", "literal"):
        reject(limit, "unstable limit must be evaluated before the loop")
    binding = limit.attrs.get("binding")
    if limit.kind == "name" and binding is None:
        reject(limit, "missing limit binding")
    binding = aliases.get(binding, binding)
    pending = [(node, False) for node in loop.attrs["body"]]
    while pending:
        node, nested = pending.pop()
        if node.kind == "continue":
            targets_loop = not nested if node.value is None else node.value == loop.attrs.get("label")
            if targets_loop and not loop.attrs["body"][0].attrs.get("latched"):
                reject(node, "continue bypasses the index step")
        if binding is not None and (node.kind == "assign" or node.kind == "prefix" and node.value in ("mut", "move")):
            place = node.children[0]
            target = place.attrs.get("binding")
            if place.kind == "name" and aliases.get(target, target) == binding:
                reject(node, "loop body can change the range limit")
        nested = nested or node.kind == "while"
        # What a for loop walks is evaluated before its first round, so a continue there is one of this loop.
        pending.extend((child, nested or node.kind == "for") for child in node.attrs.get("body", ()))
        pending.extend((child, nested) for child in node.attrs.get("else", ()))
        pending.extend((child, nested) for child in expression_children(node))


def ranges(fn, stage, listed=None):
    """A range proof belongs to one final step under a strict typed guard.

    `listed` holds the nodes of this unchanged body in `pass_verify.nodes` order.
    """
    if listed is None:
        all_nodes, named = _survey(fn.children)
    else:
        unnamed = _EVIDENCE.isdisjoint
        all_nodes, named = listed, [node for node in listed if not unnamed(node.attrs)]
    candidates = {id(n): n for n in named
                  if "range_step" in n.attrs or "step_proof" in n.attrs or "index_floor" in n.attrs
                  or n.attrs.get("loop_index") or n.attrs.get("latched")
                  or "range_inclusive" in n.attrs or "range_exit" in n.attrs}
    if not candidates:
        return

    def reject(node, reason):
        pass_verify.failure(stage, fn.value, node, "range induction: " + reason)

    # Collect aliases and writes once even for nested loops. Mutable aliases
    # of whole variables share storage. A loan of an element alone cannot
    # replace its container or change its length. The generated index has a
    # fresh binding and its only assignment must be the latch itself.
    aliases, written = {}, []
    for node in all_nodes:
        kind = node.kind
        if kind == "bind":
            if node.attrs.get("alias_mutable") and node.children:
                place = node.children[0]
                if place.kind == "name":
                    identity = place.attrs.get("binding")
                    aliases[node.attrs.get("binding")] = aliases.get(identity, identity)
        elif kind == "assign" or kind == "prefix" and node.value in ("mut", "move"):
            place = node.children[0]
            if place.kind == "name":
                written.append(place.attrs.get("binding"))
    # A write names its storage through the aliases of the whole function,
    # including one declared after it.
    writes = {}
    for target in written:
        target = aliases.get(target, target)
        writes[target] = writes.get(target, 0) + 1

    for scope in named:
        if not scope.attrs.get("range_scope"):
            continue
        block = scope.attrs.get("body", ())
        if not block or block[-1].kind != "while":
            continue
        loop = block[-1]
        body = loop.attrs.get("body", ())
        if not body or not loop.children:
            continue
        guard, step = loop.children[0], body[-1]
        declarations = [n for n in block[:-1] if n.kind == "bind" and n.attrs.get("loop_index")]
        if not declarations and id(guard) not in candidates and id(step) not in candidates:
            continue
        if not _scope(scope) or len(loop.children) != 1:
            reject(scope, "range scope must execute unconditionally")
        if len(declarations) != 1:
            reject(step, "missing unique index declaration")
        decl, = declarations
        candidates.pop(id(decl), None)
        binding = decl.attrs.get("binding")
        ty = decl.attrs.get("resolved")
        if (binding is None or getattr(ty, 'name', None) not in INTEGER_TYPES or ty.elem is not None
                or len(decl.children) != 1 or decl.children[0].attrs.get("resolved") != ty):
            reject(decl, "invalid index initializer")
        # a..=b tests i <= end and must leave before the step at i == end.
        inclusive = "range_inclusive" in guard.attrs
        if (guard.kind != "binary" or guard.value != ("<=" if inclusive else "<") or len(guard.children) != 2
                or guard.attrs.get("resolved") != BOOL or (inclusive and guard.attrs["range_inclusive"] is not True)):
            reject(guard, "missing strict loop limit")
        if inclusive:
            if len(body) < 2 or not _last_round(body[-2], guard, binding):
                reject(guard, "inclusive range must leave before the step at its end")
            candidates.pop(id(body[-2]), None)
        if (step.kind != "assign" or step.value != "+=" or len(step.children) != 2
                or "step_proof" not in step.attrs or not step.children[0].attrs.get("loop_step")):
            reject(step, "missing generated increment")
        latched = len(body) == (3 if inclusive else 2) and body[0].attrs.get("latched") is True
        if ("range_step" in step.attrs) != latched:
            reject(step, "step and continue latch disagree")
        if latched:
            latch = body[0]
            if not _scope(latch) or latch.attrs.get("label") != loop.attrs.get("label") or step.attrs["range_step"] is not True:
                reject(latch, "invalid continue target")
            candidates.pop(id(latch), None)
        index, end = guard.children
        _body_evidence(loop, end, reject, aliases)
        if end.kind == "literal" and (type(end.value) is not int
                                     or not INTEGER_TYPES[ty.name].low <= end.value <= INTEGER_TYPES[ty.name].high):
            reject(guard, "loop limit outside the induction type")
        target, delta = step.children
        if any(n.kind != "name" or n.attrs.get("binding") != binding for n in (index, target)):
            reject(step, "guard and step must use the declared index")
        if (any(n.attrs.get("resolved") != ty for n in (index, end, target, delta))
                or delta.kind != "literal" or type(delta.value) is not int or delta.value != 1):
            reject(step, "expected a same-type unit increment")
        if writes.get(binding, 0) != 1:
            reject(step, "another write or mutable loan invalidates the guard")
        if "index_floor" in guard.attrs:
            floor = guard.attrs["index_floor"]
            if type(floor) is not int or floor != constant_integer(decl.children[0]):
                reject(guard, "lower bound does not match the initializer")
        candidates.pop(id(guard), None)
        candidates.pop(id(step), None)
    if candidates:
        reject(next(iter(candidates.values())), "proof outside a range loop")


def increment(name, node, facts):
    """Recheck the unchecked addition against live bounds at emission."""
    from crank_lang.ir.bounds_facts import VolatileView
    from crank_lang.ir.bounds_audit import _storage

    if node.kind == "assign" and node.value == "+=" and len(node.children) == 2:
        place, delta = node.children
        key = _storage(place)
        if (key is not None and delta.kind == "literal" and type(delta.value) is int
                and delta.value >= 0 and place.attrs.get("resolved") == delta.attrs.get("resolved") == Ty("usize")):
            ceiling = INTEGER_TYPES["usize"].high - delta.value
            for relation, subject, slack, *others in facts:
                if subject != key or type(slack) is not int:
                    continue
                if isinstance(relation, tuple):
                    if (len(relation) == 2 and relation[0] == "limit" and type(relation[1]) is int
                            and not others and slack == 0 and 0 < relation[1] <= ceiling + 1):
                        return
                elif ((type(relation) is int and relation >= 0 or isinstance(relation, VolatileView))
                      and len(others) <= 1 and slack >= -1):
                    # index + slack (+ unsigned addend) < length <= 2**63 - 1.
                    if 0 <= (1 << 63) - 2 - slack <= ceiling:
                        return
    pass_verify.failure("loop step", name, node, "unchecked increment lacks a live upper bound")


def offsets(functions, decisions):
    """Validate each unsigned difference against the counter's whole write history."""
    pending = set(decisions)
    for fn in functions:
        if not pending:
            return
        body = tuple(pass_verify.nodes(fn.children))
        selected = [node for node in body if id(node) in pending]
        if not selected:
            continue
        declarations = {}
        invalid = set()

        def name(node):
            return node.attrs.get("binding") if node.kind == "name" else None

        for node in body:
            if node.kind == "bind" and node.children:
                if node.attrs.get("borrow_alias") or node.attrs.get("alias_mutable"):
                    invalid.add(name(node.children[0]))
                else:
                    declarations[node.attrs.get("binding")] = node
            elif node.kind == "assign" and node.value != "+=":
                invalid.add(name(node.children[0]))
            elif node.kind == "prefix" and node.value in ("mut", "move", "ref"):
                invalid.add(name(node.children[0]))

        def reject(expr):
            pass_verify.failure("monotone offset", fn.value, expr, "unchecked difference may underflow")

        for expr in selected:
            if expr.kind != "binary" or expr.value != "-" or len(expr.children) != 2:
                reject(expr)
            ty = expr.attrs.get("resolved")
            integer = INTEGER_TYPES.get(ty.name) if ty else None
            counter, snapshot = map(name, expr.children)
            start, base = declarations.get(counter), declarations.get(snapshot)
            if (not integer or integer.low != 0 or start is None or base is None
                    or not start.attrs.get("mutable") or base.attrs.get("mutable")
                    or counter in invalid or snapshot in invalid
                    or any(n.attrs.get("resolved") != ty for n in (start, base, *expr.children))):
                reject(expr)
            # Either the counter began at the snapshot or the snapshot was
            # read from the counter. Subsequent checked unsigned adds only grow.
            if name(start.children[0]) != snapshot and name(base.children[0]) != counter:
                reject(expr)
            pending.discard(id(expr))
    if pending:
        pass_verify.failure("monotone offset", "<module>", None, "unknown difference")
