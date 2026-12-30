"""Escaping closures (docs/design/closures-design.md section 3.4, 3.5).

`try closure_in(arena, fn [copy k, move buf](x: i32) -> i32 { ... })` gives an
`own fn(i32) -> i32`: an owning callable whose environment is charged to the
named arena, so creation is fallible and `try` sits on the creating line.

Lowering is done once on the source tree so that every backend (interpreter,
native, Clang Wasm, Direct Wasm) sees only ordinary records, enums, arena
buffers, matches and direct calls. The value is the design's {code, env}
pair: the enum tag is the code word and the payload is a handle to the
environment, which lives in the arena:

- every `own fn(P...) -> R` signature becomes an enum `ClosureFn_k` whose
  variants are the closure literals created at that signature, each holding
  a `Buffer(ClosureEnv_n)` reserved from the arena, so the value's size does
  not depend on any environment;
- each literal's environment is a record `ClosureEnv_n` of its captures and
  its body is lifted to `closure_body_n(captures..., params...)`;
- `closure_in(arena, literal)` becomes `closure_make_n(mut arena, captures...)`,
  which reserves the environment in the arena (the fallible step), stores
  the captures there and builds the variant;
- a call `f(x)` through an `own fn` local becomes
  `closure_call_k(f, x)`, a match over the code word whose arms call the
  lifted bodies directly;
- devirtualisation: a whole-program flow pass (`literal_sets`) finds the
  literals that can reach each call site through bindings, moves, returns and
  `own fn` parameters. One literal, or a few (DIRECT_LITERALS), call
  `closure_call_k_only_...`, whose arms for those literals call the body
  directly and whose other arms are unreachable and defer to the full
  dispatcher out of line, so the small dispatcher inlines at the site.

Cleanup of the environment is the enum's own drop: `move` captures are owned
fields of the arena-resident record and drop exactly once, in field (capture-list)
order, when the value's last owner goes out of scope.

The checker runs twice only when the program creates an escaping closure: a
probe pass types the original program (own fn values typed as such, capture
types recorded), then the rewritten program is checked with the full
ownership rules. Programs without `closure_in` take the single-pass path and
compile to byte-identical output.
"""
from crank_lang.semantics.affine import Affine
from crank_lang.frontend.closures import body_names, capture_hint, complete
from crank_lang.frontend.frontend import Node, Parser, Ty, VOID, clone_ast
from crank_lang.integer_types import LANGUAGE_INTEGERS

INTRINSIC = "closure_in"
# A site reached by at most this many literals gets a dispatcher that calls
# those bodies directly; above it the full dispatcher is used: a match on the
# enum tag, or for two-word signatures an indirect call through the code word.
DIRECT_LITERALS = 4

# Scalars a two-word own fn may pass and capture. The code word is a function
# value, which takes only scalars and EnvPtr (E711); the environment is left
# in the arena with nothing to drop, so captures must not own anything.
_TWO_WORD_SCALARS = LANGUAGE_INTEGERS | {"f32", "f64", "bool"}


def _scalar(ty):
    return isinstance(ty, Ty) and ty.name in _TWO_WORD_SCALARS and ty.elem is None and not ty.args


def _plain_capture(ty):
    """A capture the environment can hold without a drop: a scalar or a fixed
    array of them. It is read through closure_env_read, never passed through
    the code word, so it need not be a function-value scalar."""
    if _scalar(ty):
        return True
    return (isinstance(ty, Ty) and ty.name == "array" and type(ty.size) is int
            and _plain_capture(ty.elem))


ESCAPING_MODES = frozenset({"copy", "move"})


def is_own_function_type(ty):
    return ty is not None and ty.name == "fn" and ty.size == "own"


def own_function_type(params, result):
    """own fn(P...) -> R: an owning, escaping callable (code + environment)."""
    return Ty("fn", result, "own", tuple(params))


def nodes(roots):
    """Every node below roots, the values of record fields included."""
    stack = list(roots)
    while stack:
        node = stack.pop()
        if not isinstance(node, Node):
            continue
        yield node
        stack.extend(node.children)
        stack.extend(node.attrs.get("fields", {}).values())
        for value in node.attrs.values():
            if isinstance(value, Node): stack.append(value)
            elif isinstance(value, list): stack.extend([v for v in value if isinstance(v, Node)])


def _is_creation(node):
    return (node.kind == "call" and node.children and node.children[0].kind == "name"
            and node.children[0].value == INTRINSIC)


def uses_escaping(program):
    """True when the program creates an escaping closure or names own fn."""
    for node in nodes(program.children):
        if _is_creation(node):
            return True
        for value in node.attrs.values():
            if isinstance(value, Ty) and _mentions_own(value):
                return True
    return False


def _mentions_own(ty):
    if ty is None or not isinstance(ty, Ty):
        return False
    return is_own_function_type(ty) or _mentions_own(ty.elem) or any(_mentions_own(a) for a in ty.args)


def tag(program):
    """Give each creation and each candidate call a stable id shared by clones."""
    number = 0
    for node in nodes(program.children):
        if node.kind == "call":
            node.attrs["escaping_id"] = number
            number += 1


def _creation_literal(expression):
    """The literal of `closure_in(arena, literal)` or of a `try` of it, else None."""
    if expression.kind == "prefix" and expression.value == "try": expression = expression.children[0]
    literal = expression.children[-1] if _is_creation(expression) else None
    return literal if literal is not None and literal.kind == "closure" else None


def complete_creations(program):
    """Write the types a `closure_in` literal leaves out where the own fn type is
    written: a let with a type, the function's result, a parameter it is passed to,
    a record field, a variant's payload or an array element.

    It runs before the probe, so both checks and the lowering see the long form."""
    functions = {n.value: n for n in program.children if n.kind == "fn" and not any(p.attrs["comptime"] for p in n.attrs["params"])}

    declarations = {n.value: n for n in program.children if n.kind in {"type", "enum"}}

    def give_fields(record, name):
        types = {f.value: f.attrs["type"] for f in declarations[name].children} if name in declarations else {}
        for field, expression in record.attrs["fields"].items(): give(expression, types.get(field))

    def give_payload(node):
        """Enum.Variant(value), or Enum.Variant { field: value }, which is a call with the fields as a record."""
        owner, variant = node.children[0].children[0], node.children[0].value
        enum = declarations.get(owner.value) if owner.kind == "name" else None
        payload = next((v.attrs["type"] for v in enum.children if v.value == variant), None) if enum is not None and enum.kind == "enum" else None
        if payload is None or len(node.children) != 2: return
        if node.children[1].attrs.get("variant_payload"): give_fields(node.children[1], payload.name)
        else: give(node.children[1], payload)

    def give(expression, want):
        literal = _creation_literal(expression)
        if want is not None and want.name == "error": want = want.elem
        if literal is not None and is_own_function_type(want): complete(literal, want)

    pending = [(n, n.attrs.get("return")) for n in program.children if n.kind in {"fn", "test"}]
    while pending:
        node, result = pending.pop()
        if node.kind == "closure": result = node.attrs["return"]
        elif node.kind == "bind" and node.children: give(node.children[0], node.attrs.get("type"))
        elif node.kind == "return" and node.children: give(node.children[0], result)
        elif node.kind == "record" and not node.attrs.get("variant_payload"): give_fields(node, node.value)
        elif node.kind == "array":
            for element in node.children: give(element, node.attrs["type"].elem)
        elif node.kind == "call" and node.children[0].kind == "member": give_payload(node)
        elif node.kind == "call" and node.children[0].kind == "name" and "names_local" not in node.children[0].attrs:
            callee = functions.get(node.children[0].value)
            if callee is not None and len(callee.attrs["params"]) == len(node.children) - 1:
                for p, arg in zip(callee.attrs["params"], node.children[1:]): give(arg, p.attrs["type"])
        # Nothing else gives a result: it is void, as for a function.
        literal = _creation_literal(node)
        if literal is not None and literal.attrs["return"] is None: literal.attrs["return"] = VOID
        for value in [*node.children, *node.attrs.values()]:
            for item in value if isinstance(value, list) else value.values() if isinstance(value, dict) else [value]:
                if isinstance(item, Node): pending.append((item, result))


def check_two_pass(checker):
    """Probe-check the program, rewrite own fn away, and check the result."""
    from crank_lang.frontend.frontend import Checker
    from crank_lang.frontend.instance_chains import release_owner
    complete_creations(checker.program)
    tag(checker.program)
    pristine = clone_ast(checker.program)
    probe = Checker(checker.program)
    probe.escaping_probe = True
    probe.escaping_records = {"creations": {}, "calls": {}}
    try: diagnostics = probe.check() or implicit_copies(probe)
    finally: release_owner(probe)
    if diagnostics:
        checker.__dict__.update(probe.__dict__)
        return diagnostics
    probe.escaping_records["sites"] = literal_sets(probe)
    write_out_instances(probe)
    rewritten = rewrite(pristine, probe.escaping_records)
    final = Checker(rewritten)
    final.escaping_done = True
    diagnostics = final.check()
    keep = {key: value for key, value in checker.__dict__.items() if key not in final.__dict__}
    checker.__dict__.update(final.__dict__)
    checker.__dict__.update(keep)
    return diagnostics


def _written(ty, applications):
    """ty with each instance name spelled as the application it stands for."""
    if not isinstance(ty, Ty):
        return ty
    ty = applications.get(ty.name, ty)
    return Ty(ty.name, _written(ty.elem, applications), ty.size, tuple(_written(a, applications) for a in ty.args))


def write_out_instances(probe):
    """Spell recorded types as the rewritten source does: Box(i32), not its instance.

    The probe's generic elaboration names each instance (@data_0). The rewrite
    starts from the tree before it and is elaborated again, so an instance name
    there would be unknown, and a signature would not match its own spelling."""
    applications = {instance.name: Ty(name, args=arguments)
                    for (name, arguments), instance in probe.data.instances.items()}
    if not applications:
        return

    def written(ty): return _written(ty, applications)
    records = probe.escaping_records
    for record in records["creations"].values():
        record["type"] = written(record["type"])
        record["captures"] = [(name, mode, written(ty)) for name, mode, ty in record["captures"]]
    records["calls"] = {key: written(ty) for key, ty in records["calls"].items()}


# ----------------------------------------------------------------- probe pass

def _escaping_mode(checker, name):
    """The mode an escaping closure can take the local with: move for an owner,
    copy for anything else. Only hints read it, so it never fails itself."""
    from crank_lang.frontend.frontend import Fault
    for scope in reversed(checker.scopes):
        ty = getattr(scope.get(name), "ty", None)
        if isinstance(ty, Ty):
            try: return "move" if checker.owns_value(ty) or _mentions_own(ty) else "copy"
            except Fault: return "copy"
    return "copy"


def _head_with(literal, name, mode):
    """The head of the literal with the capture of name written in mode."""
    captures = ", ".join(f"{mode if c.value == name else c.attrs['mode']} {c.value}" for c in literal.attrs["captures"])
    params = ", ".join(p.value for p in literal.attrs["params"])
    return f"fn [{captures}]({params}) {{ ... }}"


def _mode_hint(checker, literal, name):
    """What to write for a ref or mut capture, which an escaping closure cannot hold."""
    mode = _escaping_mode(checker, name)
    why = (f"{name} is an owner, so the closure takes it and drops it with its environment" if mode == "move"
           else f"the closure keeps its own copy of {name}, so later changes to {name} are not seen")
    return (f"Escaping closures own their environment: capture with copy or move. Here write {_head_with(literal, name, mode)}: "
            f"{why}. A closure that is only called during the call can stay a ref fn argument and borrow {name}.")


def check_creation(checker, n):
    """Type `closure_in(arena, literal)` in the probe pass; return !own fn."""
    callee, *args = n.children
    if len(args) != 2 or args[1].kind != "closure":
        checker.fail("E231", "closure_in takes an arena and a closure literal", n,
                     "Write try closure_in(mut space, fn [copy k](x: i32) -> i32 { ... }).")
    place, literal = args
    target = place.children[0] if place.kind == "prefix" and place.value == "mut" else place
    got = checker.expr(target)
    if got != Ty("Arena"):
        checker.fail("E231", f"An escaping closure needs an Arena, found {got}", place,
                     "The environment of an escaping closure lives in an arena; pass the arena that owns them.")
    captures = []
    seen = set()
    for capture in literal.attrs["captures"]:
        mode = capture.attrs["mode"]
        if capture.value in seen:
            checker.fail("E235", f"Duplicate capture {capture.value}", capture,
                         f"Name {capture.value} once in the capture list: one mode holds it for the whole closure.")
        seen.add(capture.value)
        if not any(capture.value in scope for scope in checker.scopes):
            checker.fail("E235", f"Capture {capture.value} is not a local of the enclosing function", capture,
                         "Only enclosing locals and parameters can be captured.")
        if mode not in ESCAPING_MODES:
            checker.fail("E232", f"An escaping closure cannot capture with {mode}", capture,
                         _mode_hint(checker, literal, capture.value))
        ty = checker.lookup(capture.value, capture).ty
        if ty.name in checker.dyn_views or checker.exclusive_record(ty):
            checker.fail("E171", "A borrowed trait view cannot be captured", capture)
        held = ty
        while held.name == "array": held = held.elem
        if held.name == "error":
            checker.fail("E232", f"An escaping closure cannot capture {capture.value}, a result that may have failed", capture,
                         "Handle it with try or catch before the closure, and capture the value.")
        # An own fn is an owner even while the probe types it as plain data.
        owner = checker.owns_value(ty) or _mentions_own(ty)
        if mode == "copy" and owner:
            checker.fail("E232", f"Cannot copy-capture owner {capture.value}", capture,
                         f"Capture it with move: {_head_with(literal, capture.value, 'move')}. The closure then owns "
                         f"{capture.value} and drops it with its environment, so {capture.value} cannot be used after this line.")
        if mode == "move" and _mentions_signature(ty, literal):
            checker.fail("E232", f"A closure cannot own {capture.value}, a closure of its own signature", capture,
                         "The environment would contain itself; call it before creating this closure or pass it as an argument.")
        if mode == "move" and not owner:
            checker.fail("E232", f"move capture of {capture.value} needs an owner", capture,
                         f"Capture it with copy: {_head_with(literal, capture.value, 'copy')}. "
                         f"{capture.value} is a {ty}, which owns nothing to move.")
        captures.append((capture.value, mode, ty))
    params = literal.attrs["params"]
    bare = next((p for p in params if p.attrs["type"] is None), None)
    if bare is not None:
        checker.fail("E234", f"Closure parameter {bare.value} needs a type: no own fn type is written here", bare,
                     "Write the parameter types, or give them by let f: own fn(i32) -> i32 = try closure_in(...).")
    declared = seen | {p.value for p in params}
    for p in params:
        if p.value in seen:
            checker.fail("E235", f"Closure parameter {p.value} shadows a capture", p,
                         f"Rename the parameter, or remove {p.value} from the capture list if the body means the argument.")
    bound, read = body_names(literal.children, into_literals=True)
    declared |= bound
    for m in read:
        if m.value not in declared and any(m.value in scope for scope in checker.scopes):
            # An owner can only be moved in: [copy name] would be the next error, E232.
            checker.fail("E229", f"Closure uses {m.value} without capturing it", m,
                         capture_hint(literal, m.value, _escaping_mode(checker, m.value)))
    _refuse_type_parameters(checker, literal, captures, declared, read)
    _check_body(checker, literal, captures)
    for value, mode, ty in captures:
        if mode == "move":
            # The environment takes the owner; the probe consumes it like a move argument.
            checker.expr(Node("prefix", literal.token, "move", [Node("name", literal.token, value)]))
    ty = own_function_type(tuple(p.attrs["type"] for p in params), literal.attrs["return"])
    from crank_lang.frontend.error_handlers import failure_enum
    error = failure_enum(checker, "core.mem", "Error")
    owned = tuple(checker.owns_value(p.attrs["type"]) or _mentions_own(p.attrs["type"]) for p in params)
    checker.escaping_records["creations"][n.attrs["escaping_id"]] = {
        "captures": captures, "type": ty, "error": error, "owned": owned}
    return Ty("error", ty, error)


def _depends(ty, parameters):
    return isinstance(ty, Ty) and (ty.name in parameters or isinstance(ty.size, Affine)
                                   or _depends(ty.elem, parameters) or any(_depends(a, parameters) for a in ty.args))


def _refuse_type_parameters(checker, literal, captures, declared, read):
    """One environment record and one lifted body serve every copy of a generic
    function, so the literal cannot depend on its compile-time parameters.
    `read` is every name node of the body."""
    parameters = checker.generics | set(checker.integer_params)
    if not parameters:
        return

    def depends(ty): return _depends(ty, parameters)
    if (any(depends(ty) for _, _, ty in captures)
            or any(depends(ty) for m in nodes([literal]) for ty in m.attrs.values())
            or any(m.value in parameters and m.value not in declared for m in read)):
        checker.fail("E233", "An escaping closure cannot use a compile-time parameter of its generic function yet", literal,
                     "Create it in a function with concrete types.")


def _check_body(checker, literal, captures):
    """Type the body as the lifted function will see it, so calls through own
    fn values and nested creations inside it are recorded for the rewrite."""
    from crank_lang.frontend.frontend import Binding, Fault
    saved = (checker.scopes, checker.ret, checker.loop, getattr(checker, "active_iteration", None))
    scope = {}
    for name, mode, ty in captures:
        scope[name] = Binding(ty, False, mode == "move" and checker.owns_value(ty))
    for p in literal.attrs["params"]:
        checker.valid_type(p.attrs["type"], p, True)
        scope[p.value] = Binding(p.attrs["type"], False, False)
    checker.scopes = [scope]
    checker.ret = literal.attrs["return"]
    checker.loop = 0
    if saved[3] is not None:
        checker.active_iteration = type(saved[3])()
    try:
        checker.block(literal.children)
        if not checker.void_result(checker.ret) and not checker.returns(literal.children):
            checker.fail("E105", f"Closure may finish without returning {checker.ret}", literal)
    finally:
        checker.scopes, checker.ret, checker.loop = saved[0], saved[1], saved[2]
        if saved[3] is not None:
            checker.active_iteration = saved[3]


def _mentions_signature(ty, literal):
    want = own_function_type(tuple(p.attrs["type"] for p in literal.attrs["params"]), literal.attrs["return"])
    stack = [ty]
    while stack:
        current = stack.pop()
        if not isinstance(current, Ty):
            continue
        if current == want:
            return True
        stack.append(current.elem)
        stack.extend(current.args)
    return False


def check_own_call(checker, n, ty):
    """Type `f(x)` through an own fn local in the probe pass."""
    args = n.children[1:]
    if len(args) != len(ty.args):
        checker.fail("E108", f"{n.children[0].value} expects {len(ty.args)} arguments, found {len(args)}", n)
    for want, arg in zip(ty.args, args):
        checker.expect_data(want, arg)
        checker.expect_type(want, checker.expr(arg), arg)
    checker.escaping_records["calls"][n.attrs["escaping_id"]] = ty
    return ty.elem


def implicit_copies(probe):
    """E160: an own fn is an owner, so a plain use that would copy it is rejected.

    Allowed: calling it, `move f`, `ref f`, giving it another value, and
    passing it to a read-only `ref` parameter. The rewritten value holds an
    arena buffer and so is an owner for the final check too; reporting here
    keeps the diagnostic on the source name rather than on the synthesised enum.
    """
    from crank_lang.frontend.frontend import Fault
    diagnostics = []
    for fn in probe.program.children:
        if fn.kind not in {"fn", "test"}:
            continue
        allowed, owners = set(), []
        for node in nodes(fn.children):
            kind = node.kind
            if kind == "name":
                if is_own_function_type(node.attrs.get("resolved")): owners.append(node)
            elif kind == "call" and node.children:
                head = node.children[0]
                allowed.add(id(head))
                declaration = probe.functions.get(head.value) if head.kind == "name" else None
                if declaration is not None and declaration.kind == "fn":
                    for param, arg in zip(declaration.attrs.get("params", ()), node.children[1:]):
                        if param.attrs.get("readonly"):
                            allowed.add(id(arg))
            elif kind == "prefix" and node.value in {"move", "ref"} and node.children:
                allowed.add(id(node.children[0]))
            elif kind == "assign":
                allowed.add(id(node.children[0]))  # it gets another value; the one it has is not read
        for node in owners:
            if id(node) not in allowed:
                diagnostics.append(Fault("E160", f"Using {node.value} would copy an owning closure",
                                         node.token, f"Write move {node.value} or ref {node.value}.").diagnostic)
    return diagnostics


# ------------------------------------------------------------ literal flow

def _walk(roots, into_closures):
    """Nodes in source order; closure literal bodies only when asked."""
    for node in roots:
        if not isinstance(node, Node):
            continue
        yield node
        if node.kind == "closure" and not into_closures:
            continue
        yield from _walk(node.children, into_closures)
        yield from _walk(node.attrs.get("fields", {}).values(), into_closures)
        for value in node.attrs.values():
            if isinstance(value, Node): yield from _walk([value], into_closures)
            elif isinstance(value, list): yield from _walk([v for v in value if isinstance(v, Node)], into_closures)


def _union(a, b):
    return None if a is None or b is None else a | b


def literal_sets(probe):
    """Whole-program flow of closure literals into own fn call sites.

    Returns {call escaping_id: frozenset of creation escaping_ids, or None when
    unknown}. Values flow through let bindings, moves, returns of named
    functions and own fn parameters of named functions (the union over every
    call site) and record fields; anything else (buffers, assigned locals,
    captures, calls inside closure bodies) is unknown and keeps the full
    dispatcher. Record fields are keyed by record
    type and field name: every record literal and field assignment of that
    key joins its set. A wrong set only costs speed, never behaviour: the
    arms a narrowed dispatcher leaves out defer to the full dispatcher.
    """
    records = probe.escaping_records
    creations, calls = records["creations"], records["calls"]
    fns = {fn.value: fn for fn in probe.program.children if fn.kind == "fn"}

    def own_param(fn, index):
        params = fn.attrs.get("params", ())
        return index < len(params) and _mentions_own(params[index].attrs.get("type"))

    returns = {name: frozenset() for name, fn in fns.items() if _mentions_own(fn.attrs.get("return"))}
    params = {(name, i): frozenset() for name, fn in fns.items()
              for i in range(len(fn.attrs.get("params", ()))) if own_param(fn, i)}

    def record_key(expr):
        ty = expr.attrs.get("resolved")
        while isinstance(ty, Ty) and ty.name == "ref" and ty.elem is not None:
            ty = ty.elem
        return ty.name if isinstance(ty, Ty) else None

    # The tree does not change here, so each function is walked once and every
    # round reads, in source order, only the nodes that carry a value.
    fields, plans = {}, {}
    for name, fn in fns.items():
        outer, whole = list(_walk(fn.children, False)), list(_walk(fn.children, True))
        nested = {id(m) for c in whole if c.kind == "closure" for m in _walk(c.children, True)}
        steps = []  # (inside a literal, [(field key, stored expression)], [(parameter key, argument)])
        for n in whole:
            stores, passed = [], []
            if n.kind == "record":
                stores = [((n.value, field), expr) for field, expr in n.attrs.get("fields", {}).items()]
            elif n.kind == "assign" and n.children and n.children[0].kind == "member":
                target = n.children[0]
                stores = [((record_key(target.children[0]), target.value), n.children[1])]
            elif n.kind == "call" and n.children and n.children[0].kind == "name" and n.children[0].value in fns:
                callee = n.children[0].value
                passed = [((callee, i), arg) for i, arg in enumerate(n.children[1:]) if (callee, i) in params]
            for key, _ in stores: fields[key] = frozenset()
            if stores or passed: steps.append((id(n) in nested, stores, passed))
        plans[name] = (
            [(p.value, (name, i)) for i, p in enumerate(fn.attrs.get("params", ())) if (name, i) in params],
            {n.children[0].value for n in outer
             if n.kind == "assign" and n.children and n.children[0].kind == "name"},
            [n for n in outer if n.kind == "bind" and n.children and isinstance(n.value, str)],
            [n.children[0] for n in outer if n.kind == "return" and n.children],
            steps,
            [n for n in outer if n.kind == "call" and n.attrs.get("escaping_id") in calls and n.children[0].kind == "name"])

    def value(expr, env):
        while expr.kind == "prefix" and expr.value in {"try", "move", "ref", "borrow"} and expr.children:
            expr = expr.children[0]
        if expr.kind == "call" and expr.attrs.get("escaping_id") in creations:
            return frozenset({expr.attrs["escaping_id"]})
        if expr.kind == "call" and expr.children and expr.children[0].kind == "name":
            return returns.get(expr.children[0].value)
        if expr.kind == "name":
            return env.get(expr.value)
        if expr.kind == "member" and expr.children:
            return fields.get((record_key(expr.children[0]), expr.value))
        return None

    def environment(name):
        own, assigned, binds = plans[name][:3]
        env = {parameter: params[key] for parameter, key in own}
        for n in binds:
            got = None if n.value in assigned else value(n.children[0], env)
            env[n.value] = _union(env[n.value], got) if n.value in env else got
        return env

    for _ in range(64):
        changed = False
        for name in fns:
            env = environment(name)
            if name in returns:
                ret = returns[name]
                for expr in plans[name][3]:
                    ret = _union(ret, value(expr, env))
                if ret != returns[name]:
                    returns[name], changed = ret, True
            for inside, stores, passed in plans[name][4]:
                for key, expr in stores:
                    got = _union(fields[key], value(expr, {} if inside else env))
                    if got != fields[key]:
                        fields[key], changed = got, True
                for key, arg in passed:
                    got = _union(params[key], None if inside else value(arg, env))
                    if got != params[key]:
                        params[key], changed = got, True
        if not changed:
            break
    else:
        return {}
    sites = {}
    for name in fns:
        env = environment(name)
        for n in plans[name][5]:
            sites[n.attrs["escaping_id"]] = env.get(n.children[0].value)
    return sites


# --------------------------------------------------------------------- rewrite

class _Rewriter:
    def __init__(self, program, records):
        self.program = program
        self.records = records
        self.signatures = {}      # own fn Ty -> enum name
        self.variants = {}        # enum name -> [(variant, env, captures)]
        self.owned = {}           # enum name -> whether each parameter is an owner, which a dispatcher moves on
        self.decls = []
        self.numbers = {}         # creation escaping_id -> literal number
        self.partial = {}         # enum name -> {tuple of literal numbers}
        self.two_word = set()     # own fn Ty lowered to {code, env}
        self.site = program.token  # the source that the next synthesised text is for
        self.sites = {}           # enum name -> the first creation, call or type of its signature
        self.called = set()       # enum names with a call through a value
        self.stand_ins = {}       # name in synthesised text -> type it stands for
        self.made = {}            # made name -> what it was made from, for ir/stable_names.py

    def spell(self, ty):
        """Spelling of a type for synthesised declarations.

        The compiler's own name of a generic declaration (@template_0_Box) is
        no source text, so such a type is written as a stand-in that parse
        replaces by the type itself."""
        if is_own_function_type(ty):
            raise ValueError("own fn must be renamed before spelling")
        text = str(ty)
        if "@" not in text:
            return text
        for name, known in self.stand_ins.items():
            if known == ty:
                return name
        name = f"closure_env_type_{len(self.stand_ins)}"  # E236 in source, so no program type has it
        self.stand_ins[name] = ty
        return name

    def parse(self, text):
        declarations = _parse(text, self.site)
        if self.stand_ins:
            for node in nodes(declarations):
                for key, value in node.attrs.items():
                    if isinstance(value, Ty):
                        node.attrs[key] = self.replace_stand_ins(value)
        return declarations

    def replace_stand_ins(self, ty):
        if not isinstance(ty, Ty):
            return ty
        if ty.name in self.stand_ins:
            return self.stand_ins[ty.name]
        return Ty(ty.name, self.replace_stand_ins(ty.elem), ty.size, tuple(self.replace_stand_ins(a) for a in ty.args))

    def enum_for(self, ty):
        if ty not in self.signatures:
            name = f"ClosureFn_{len(self.signatures)}"
            self.signatures[ty] = name
            self.sites[name] = self.site
            self.made[name] = f"ClosureFn for {ty}"
            self.made["closure_call_" + name[len("ClosureFn_"):]] = f"closure_call for {ty}"
            self.variants[name] = []
        return self.signatures[ty]

    def rename(self, ty):
        if not isinstance(ty, Ty):
            return ty
        if is_own_function_type(ty):
            return Ty(self.enum_for(Ty(ty.name, ty.elem, ty.size, ty.args)))
        elem = self.rename(ty.elem) if isinstance(ty.elem, Ty) else ty.elem
        args = tuple(self.rename(a) for a in ty.args)
        if elem is ty.elem and args == ty.args:
            return ty
        return Ty(ty.name, elem, ty.size, args)

    def rename_attrs(self):
        """Rename every own fn type, and drop the id of each call that was not lowered."""
        for node in nodes(self.program.children):
            attrs = node.attrs
            if not attrs:
                continue
            attrs.pop("escaping_id", None)
            self.site = node.token
            for key, value in list(attrs.items()):
                if isinstance(value, Ty):
                    attrs[key] = self.rename(value)

    def run(self):
        creations = []
        calls = []
        origins = {}
        for declaration in self.program.children:
            count = 0
            for node in nodes([declaration]):
                if node.kind == "call" and node.attrs.get("escaping_id") in self.records["creations"]:
                    creations.append(node)
                    count += 1
                    origins[node.attrs["escaping_id"]] = f"closure_in {count} of {declaration.value}"
                elif node.kind == "call" and node.attrs.get("escaping_id") in self.records["calls"]:
                    calls.append(node)
        self.two_word = self.two_word_signatures()
        for number, node in enumerate(sorted(creations, key=lambda n: n.attrs["escaping_id"])):
            origin = origins[node.attrs["escaping_id"]]
            for made in ("ClosureEnv", "Closure", "closure_body", "closure_make", "closure_entry"):
                self.made[f"{made}_{number}"] = f"{made} for {origin}"
            self.creation(node, number)
        for node in calls:
            self.call(node)
        self.rename_attrs()
        self.emit_enums()
        lowered = set(self.signatures.values())
        for node in self.decls:
            if node.value in lowered: node.attrs["closure_value"] = True  # arena_provenance.py reports these as E230
            self.program.children.append(node)
        self.program.attrs["made_names"] = self.made
        # The environments behind a value of each signature, which its EnvPtr does not name (semantics/task_loans.py).
        self.program.attrs["closure_environments"] = {
            signature: tuple(variant[1] for variant in variants) for signature, variants in self.variants.items()}
        return self.program

    def two_word_signatures(self):
        """Signatures lowered to the record {code: fn(EnvPtr, P...) -> R, env: EnvPtr}.

        Every parameter and the result must be a scalar, and every capture of
        every literal a scalar or fixed array of them: the code word is a
        function value, and the environment stays in its arena without a drop
        (arena reset reclaims it; arena_provenance.py follows the EnvPtr to its
        arena and rejects a call after the reset, E230). Other signatures keep
        the enum of environment buffers.
        """
        eligible = {}
        for record in self.records["creations"].values():
            ty = record["type"]
            key = Ty(ty.name, ty.elem, ty.size, ty.args)
            fits = (all(_scalar(p) for p in ty.args) and (ty.elem == VOID or _scalar(ty.elem))
                    and all(_plain_capture(cty) for _, _, cty in record["captures"]))
            eligible[key] = eligible.get(key, True) and fits
        return {ty for ty, fits in eligible.items() if fits}

    def creation(self, node, number):
        record = self.records["creations"][node.attrs["escaping_id"]]
        ty, captures = record["type"], record["captures"]
        self.site = node.children[0].token
        enum = self.enum_for(ty)
        _, place, literal = node.children
        token = node.token
        env = f"ClosureEnv_{number}"
        variant = f"Closure_{number}"
        body = f"closure_body_{number}"
        self.variants[enum].append((variant, env, captures, number))
        self.owned[enum] = record["owned"]
        # The lifted body: owned captures are borrowed from the environment.
        params = [Node("param", token, name, attrs=_param_attrs(self.rename(cty), mode == "move"))
                  for name, mode, cty in captures]
        params += [Node("param", p.token, p.value, attrs=_param_attrs(self.rename(p.attrs["type"]), False))
                   for p in literal.attrs["params"]]
        self.decls.append(Node("fn", literal.token, body, literal.children,
                               {"params": params, "return": self.rename(literal.attrs["return"]),
                                "using": None, "constraints": [], "closure": True}))
        fields = "\n".join(f"    {name}: {self.spell(self.rename(cty))}" for name, _, cty in captures)
        self.decls.extend(self.parse(f"type {env} {{\n{fields}\n}}\n"))
        capture_params = "".join(f", {name}: {self.spell(self.rename(cty))}" for name, _, cty in captures)
        values = ", ".join(f"{name}: {'move ' if mode == 'move' else ''}{name}" for name, mode, _ in captures)
        error = self.spell(record["error"]) if record["error"] else ""
        names = {name for name, _, _ in captures}
        space, environment = _other_name("space", names), _other_name("environment", names)
        if Ty(ty.name, ty.elem, ty.size, ty.args) in self.two_word:
            self.two_word_creation(ty, enum, env, captures, number, error, space, environment)
        else: self.decls.extend(self.parse(
            f"fn closure_make_{number}({space}: mut Arena{capture_params}) -> {error}!{enum} {{\n"
            f"    mut {environment} = try buffer.reserve({env}, mut {space}, 1)\n"
            f"    try buffer.push(mut {environment}, {env}{{{values}}})\n"
            f"    return {enum}.{variant}(move {environment})\n"
            f"}}\n"))
        self.numbers[node.attrs["escaping_id"]] = number
        arguments = [place if place.kind == "prefix" and place.value == "mut"
                     else Node("prefix", place.token, "mut", [place])]
        for name, mode, _ in captures:
            value = Node("name", token, name)
            arguments.append(Node("prefix", token, "move", [value]) if mode == "move" else value)
        node.children = [Node("name", node.children[0].token, f"closure_make_{number}"), *arguments]
        node.attrs["names_function"] = f"closure_body_{number}"
        node.attrs.pop("escaping_id", None)

    def two_word_creation(self, ty, enum, env, captures, number, error, space, environment):
        """closure_make_n for a two-word signature and the adapter its code word names.

        closure_entry_n(env, args...) reads the captures through the EnvPtr and
        calls the lifted body; its address is the code word. The environment
        buffer is dropped at the end of closure_make_n, but its bytes stay in
        the arena that charged them until arena_reset, which E230 orders after
        every call through the value.
        """
        capture_params = "".join(f", {name}: {self.spell(self.rename(cty))}" for name, _, cty in captures)
        values = ", ".join(f"{name}: {name}" for name, _, _ in captures)
        params = "".join(f", a{i}: {self.spell(self.rename(p))}" for i, p in enumerate(ty.args))
        forwarded = [f"a{i}" for i in range(len(ty.args))]
        result = "" if ty.elem == VOID else f" -> {self.spell(self.rename(ty.elem))}"
        pieces = [f"closure_env_read(env, {env}).{name}" for name, _, _ in captures] + forwarded
        call = f"closure_body_{number}({', '.join(pieces)})"
        self.decls.extend(self.parse(
            f"fn closure_entry_{number}(env: EnvPtr{params}){result} {{\n"
            f"    {'return ' if ty.elem != VOID else ''}{call}\n"
            f"}}\n"))
        self.decls.extend(self.parse(
            f"fn closure_make_{number}({space}: mut Arena{capture_params}) -> {error}!{enum} {{\n"
            f"    mut {environment} = try buffer.reserve({env}, mut {space}, 1)\n"
            f"    try buffer.push(mut {environment}, {env}{{{values}}})\n"
            f"    return {enum}{{code: closure_entry_{number}, env: closure_env_address({environment})}}\n"
            f"}}\n"))

    def call(self, node):
        ty = self.records["calls"][node.attrs["escaping_id"]]
        head = node.children[0]
        self.site = head.token
        enum = self.enum_for(ty)
        self.called.add(enum)
        index = enum[len('ClosureFn_'):]
        target = f"closure_call_{index}"
        known = self.records.get("sites", {}).get(node.attrs["escaping_id"])
        if known:
            literals = tuple(sorted(self.numbers[c] for c in known if c in self.numbers))
            every = {number for _, _, _, number in self.variants[enum]}
            # The enum dispatcher already calls every body directly, so it needs
            # a narrowed copy only for a strict subset; the two-word dispatcher
            # is an indirect call, so every small set gets the compare chain.
            two_word = Ty(ty.name, ty.elem, ty.size, ty.args) in self.two_word
            narrower = set(literals) <= every if two_word else set(literals) < every
            if literals and len(literals) == len(known) and narrower and len(literals) <= DIRECT_LITERALS:
                self.partial.setdefault(enum, set()).add(literals)
                target = f"closure_call_{index}_only_{'_'.join(map(str, literals))}"
                self.made[target] = f"closure_call_{index} only " + ", ".join(sorted(f"closure_body_{n}" for n in literals))
        node.children = [Node("name", head.token, target),
                         Node("name", head.token, head.value), *node.children[1:]]
        node.attrs["supplied"] = "value"
        node.attrs.pop("escaping_id", None)

    def emit_enums(self):
        for ty, enum in self.signatures.items():
            variants = self.variants[enum]
            self.site = self.sites[enum]
            if not variants:
                # A signature named but never created still needs a type; it has no values.
                self.decls.extend(self.parse(f"enum {enum} {{\n    Unreachable\n}}\n"))
                if enum in self.called: self.emit_unreachable(ty, enum)
                continue
            if Ty(ty.name, ty.elem, ty.size, ty.args) in self.two_word:
                self.emit_two_word(ty, enum, variants)
                continue
            listing = "\n".join(f"    {variant}(Buffer({env}))" for variant, env, _, _ in variants)
            self.decls.extend(self.parse(f"enum {enum} {{\n{listing}\n}}\n"))
            index = enum[len("ClosureFn_"):]
            params = "".join(f", a{i}: {self.spell(self.rename(p))}" for i, p in enumerate(ty.args))
            forwarded = ", ".join(f"{'move ' if owner else ''}a{i}" for i, owner in enumerate(self.owned[enum]))
            result = "" if ty.elem == VOID else f" -> {self.spell(self.rename(ty.elem))}"
            arms = []
            for variant, env, captures, number in variants:
                pieces = [f"environment[0].{name}" for name, _, _ in captures]
                if forwarded: pieces.append(forwarded)
                call = f"closure_body_{number}({', '.join(pieces)})"
                arms.append(f"        {enum}.{variant}(environment) {{ return {call} }}"
                            if ty.elem != VOID else
                            f"        {enum}.{variant}(environment) {{ {call} }}")
            self.decls.extend(self.parse(
                f"fn closure_call_{index}(f: ref {enum}{params}){result} {{\n"
                f"    match borrow f {{\n" + "\n".join(arms) + "\n    }\n}\n"))
            # Devirtualised dispatchers: arms for the literals the flow analysis
            # proved can reach a site call the lifted body directly; every other
            # arm is unreachable there and defers to the full dispatcher out of
            # line, so the dispatcher stays small enough to inline.
            for literals in sorted(self.partial.get(enum, ())):
                partial_arms = []
                for (variant, env, captures, number), arm in zip(variants, arms):
                    if number in literals:
                        partial_arms.append(arm)
                        continue
                    fallback = f"closure_call_{index}(f{', ' + forwarded if forwarded else ''})"
                    partial_arms.append(f"        {enum}.{variant}(environment) {{ return {fallback} }}"
                                        if ty.elem != VOID else
                                        f"        {enum}.{variant}(environment) {{ {fallback} }}")
                name = f"closure_call_{index}_only_{'_'.join(map(str, literals))}"
                self.decls.extend(self.parse(
                    f"fn {name}(f: ref {enum}{params}){result} {{\n"
                    f"    match borrow f {{\n" + "\n".join(partial_arms) + "\n    }\n}\n"))

    def emit_unreachable(self, ty, enum):
        """The dispatcher of a signature that is called but never created. No value reaches it, and the
        calls still need a function of the right type; its body does not return, so it makes no result."""
        params = "".join(f", a{i}: {self.spell(self.rename(p))}" for i, p in enumerate(ty.args))
        result = "" if ty.elem == VOID else f" -> {self.spell(self.rename(ty.elem))}"
        function, = self.parse(f"fn closure_call_{enum[len('ClosureFn_'):]}(f: ref {enum}{params}){result} {{\n    while true {{\n    }}\n}}\n")
        function.attrs["unreachable"] = True  # origins.py: its result borrows nothing
        self.decls.append(function)

    def emit_two_word(self, ty, enum, variants):
        """The {code, env} record, its indirect dispatcher and the devirtualised ones.

        The full dispatcher is a real indirect call through the code word
        (call_indirect on Wasm, a C function pointer, the callable in the
        interpreter). A site reached by at most DIRECT_LITERALS literals
        compares the code word with each literal's adapter and calls it
        directly, so one literal is a compare plus an inlinable call; any
        other code word falls back to the indirect call.
        """
        index = enum[len("ClosureFn_"):]
        code_params = ", ".join(["EnvPtr"] + [self.spell(self.rename(p)) for p in ty.args])
        returns = "" if ty.elem == VOID else f" -> {self.spell(self.rename(ty.elem))}"
        self.decls.extend(self.parse(f"type {enum} {{\n    code: fn({code_params}){returns}\n    env: EnvPtr\n}}\n"))
        params = "".join(f", a{i}: {self.spell(self.rename(p))}" for i, p in enumerate(ty.args))
        forwarded = "".join(f", a{i}" for i in range(len(ty.args)))
        keyword = "return " if ty.elem != VOID else ""
        self.decls.extend(self.parse(
            f"fn closure_call_{index}(f: ref {enum}{params}){returns} {{\n"
            f"    let code = f.code\n"
            f"    {keyword}code(f.env{forwarded})\n"
            f"}}\n"))
        for literals in sorted(self.partial.get(enum, ())):
            tests = "".join(
                f"    if f.code == closure_entry_{number} {{ {keyword}closure_entry_{number}(f.env{forwarded}) }}\n"
                if ty.elem != VOID else
                f"    if f.code == closure_entry_{number} {{\n        closure_entry_{number}(f.env{forwarded})\n        return\n    }}\n"
                for number in literals)
            name = f"closure_call_{index}_only_{'_'.join(map(str, literals))}"
            self.decls.extend(self.parse(
                f"fn {name}(f: ref {enum}{params}){returns} {{\n{tests}"
                f"    {keyword}closure_call_{index}(f{forwarded})\n"
                f"}}\n"))


def _other_name(name, captured):
    """A name for a local of closure_make_n, whose parameters have the names of the captures."""
    while name in captured: name += "_"
    return name


def _param_attrs(ty, readonly):
    attrs = {"type": ty, "mutable": False, "comptime": False}
    if readonly:
        attrs["readonly"] = True
    return attrs


def _parse(text, site):
    parser = Parser(text, internal=True)
    for token in parser.tokens: token.made_at = site
    program = parser.program()
    if parser.diagnostics:
        raise ValueError(f"synthesised closure declaration does not parse: {parser.diagnostics[0]}\n{text}")
    return program.children


def rewrite(program, records):
    return _Rewriter(program, records).run()
