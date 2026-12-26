"""for i in a..b: lowered once its types are known to the while loop written by hand.

    if true {                     // a scope of its own, as for a lowered match
        mut i = a
        let end = b               // only when b may change while the loop runs
        while i < end { BODY  i += 1 }
    }

The step may not run before anything of BODY, so a BODY that jumps to the next
round, defers a call or declares i again sits in a scope of its own before it:

        while i < end { if true { BODY }  i += 1 }

There a continue of this loop leaves that inner scope (attribute "latched"), so
every round reaches the one step. i < end holds whenever the step runs, so it
cannot overflow, even when b is the largest value of the type.

for i in a..=b runs the round i == b too. Its loop tests i <= end and leaves
after that round, before the step:

        while i <= end { BODY  if i == end { break }  i += 1 }

BODY sits in a scope of its own under the same conditions, so a continue still
reaches the exit test. The step runs only under i < end and cannot overflow; a
loop that ends at the largest value of its type leaves through the exit test.
"""
from crank_lang.frontend.error_handlers import nodes_of
from crank_lang.frontend.frontend import BOOL, Node, Ty, clone_ast, constant_integer
from crank_lang.integer_types import INTEGER_TYPES

USIZE, BYTE = Ty("usize"), Ty("u8")


def lower_range(checker, n):
    """Check the range loop n and turn it into the tree above."""
    start, end = n.children
    token, index, body, label = n.token, n.value, n.attrs["body"], n.attrs.get("label")
    inclusive = bool(n.attrs.get("inclusive"))
    start, end = folded(start), folded(end)
    if untyped(start) and untyped(end): bound_type = BYTE if "byte" in {**start.attrs, **end.attrs} else USIZE
    else: bound_type = USIZE if untyped(end) else stable_type(checker, end, index, body)
    literals = bound_type == USIZE and untyped(start) and untyped(end)
    if literals:
        values = [constant_integer(start), constant_integer(end)]
        for bound, value in zip((start, end), values):
            if value < 0 and bound.kind == "prefix" and bound.children[0].kind == "literal":
                signed = "i32" if all(-(1 << 31) <= v < 1 << 31 for v in values) else "i64"
                checker.fail("E103", f"Literal {value} is outside the range of usize", bound,
                             f"Two literals count in usize. Write {value} as {signed} to count in {signed}.")
    statements = []

    def declare(name, value, ty, **attrs):
        bind = Node("bind", token, name, [value], {"mutable": "loop_index" in attrs, "type": ty, **attrs})
        checker.stmt(bind)
        statements.append(bind)
        found = bind.attrs["resolved"]
        if found.name not in INTEGER_TYPES or found.elem is not None:
            checker.fail("E103", f"A range loop counts integers, not {checker.type_name(found)}", value,
                         "Both ends need one integer type.")
        return found

    checker.scopes.append({})
    try:
        limit = end
        if bound_type is None and (untyped(start) or index in {m.value for m in nodes_of(end) if m.kind == "name"}):
            # A literal start has no effect to keep in order. Otherwise b names an
            # outer variable that i hides, so a is read into a name of its own.
            if not untyped(start):
                held = f"{index}__start_{token.line}_{token.col}"
                declare(held, start, None, hidden=True)
                start = Node("name", token, held)
            limit = None
        elif bound_type is not None and bound_type.name not in INTEGER_TYPES:
            checker.fail("E103", f"A range loop counts integers, not {checker.type_name(bound_type)}", end,
                         "Both ends need one integer type.")
        held = f"{index}__end_{token.line}_{token.col}"
        if limit is None: bound_type = declare(held, end, None, hidden=True)
        # With two literals, or one, the literal takes the type of the other end.
        ty = declare(index, start, bound_type if untyped(start) else None, loop_index=True)
        if literals: checker.scopes[-1][index].literal_start = values[0]
        # A negative integer expression remains a prefix or binary node so its
        # operands are checked in the induction type. Evaluate it exactly once,
        # then give both the guard and final iteration test the same binding.
        if limit is end and (bound_type is None or (end.kind != "literal" and untyped(end))):
            declare(held, end, ty, hidden=True)
            limit = None
        if limit is None: limit = Node("name", token, held)
        condition = Node("binary", token, "<=" if inclusive else "<", [Node("name", token, index), limit])
        floor = constant_integer(start)
        if floor is not None and floor > 0: condition.attrs["index_floor"] = floor
        step = Node("assign", token, "+=", [Node("name", token, index, attrs={"loop_step": True}), Node("literal", token, 1)])
        # Read only by a --no-trap build, which accepts this one step without a check.
        step.attrs["step_proof"] = "the step runs only under i < end, so i + 1 is at most end"
        tail = [step]
        if inclusive:
            # The last round leaves here, so the step never runs at i == end.
            condition.attrs["range_inclusive"] = True
            last = Node("binary", token, "==", [Node("name", token, index), clone_ast(limit)])
            tail.insert(0, Node("if", token, None, [last], {"body": [Node("break", token)], "else": [], "range_exit": True}))
        latched = continues_loop(body, label)
        if latched: step.attrs["range_step"] = True
        if latched or any(m.kind == "defer" or index in declared(m) for m in body):
            body = [Node("if", token, None, [Node("literal", token, True)],
                         {"body": body, "else": [], "match_scope": True, "range_scope": True, **({"latched": True, "label": label} if latched else {})})]
        loop = Node("while", token, None, [condition], {"body": [*body, *tail]})
        if label is not None: loop.attrs["label"] = label
        checker.stmt(loop)
        statements.append(loop)
    finally: checker.scopes.pop()
    n.kind, n.value, n.children = "if", None, [Node("literal", token, True, attrs={"resolved": BOOL})]
    n.attrs = {**{k: v for k, v in n.attrs.items() if k in {"catch_follow", "task_wait"}}, "body": statements, "else": [], "match_scope": True, "range_scope": True}


def untyped(n):
    """Whether n is built from integer literals alone, which take their type from context."""
    return constant_integer(n) is not None and not any("constant_type" in m.attrs for m in nodes_of(n))


def folded(n):
    """An arithmetic literal expression as one literal, a byte literal if it holds one."""
    value = constant_integer(n)
    if n.kind != "binary" or value is None or value < 0 or not untyped(n): return n
    return Node("literal", n.token, value, attrs={"byte": True} if any("byte" in m.attrs for m in nodes_of(n)) else {})


def stable_type(checker, end, index, body):
    """The type of end when testing it every round reads what it held on entry, else None."""
    if end.kind == "literal": return end.attrs.get("constant_type")
    length = end.kind == "member" and end.value == "len"
    place = end.children[0] if length else end
    if place.kind != "name" or place.value == index: return None
    binding = next((scope[place.value] for scope in reversed(checker.scopes) if place.value in scope), None)
    if binding is None: return USIZE if not length and place.value in checker.integer_params else None
    if (binding.mutable or binding.moves) and may_change(body, place.value): return None
    if length: return USIZE if binding.ty.name in {"array", "slice", "buffer", "str"} else None
    return binding.ty if binding.ty.name in INTEGER_TYPES else None


def may_change(body, name):
    """Whether body may assign the variable name or lend it out to be changed as a whole."""
    for n in nodes_of(body):
        if n.kind == "capture" and n.value == name: return True
        places = []
        if n.kind == "assign" or (n.kind == "prefix" and n.value in {"mut", "move", "ref"}): places = n.children[:1]
        elif n.kind == "call" and n.children[0].kind == "member": places = n.children[0].children[:1]
        if any(p.kind == "name" and p.value == name for p in places): return True
    return False


def declared(statement):
    """The names a statement adds to the block that holds it."""
    if statement.kind == "bind": return {statement.value}
    if statement.kind == "destructure": return {binding.value for binding in statement.attrs["pattern"].values()}
    return set()


def continues_loop(body, label, nested=False):
    """Whether body holds a continue of the loop it belongs to, whose label is label or None."""
    for n in body:
        if n.kind == "continue" and (n.value == label if n.value is not None else not nested): return True
        inner = nested or n.kind in {"while", "for"}
        blocks = [n.attrs.get("body") or (), n.attrs.get("else") or (), *(arm.children for arm in n.attrs.get("arms") or ())]
        # A catch handler block holds statements too; place_handlers has already put it in an if.
        if any(continues_loop(block, label, inner) for block in blocks): return True
    return False
