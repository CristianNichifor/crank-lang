"""Escaping closures (docs/CLOSURES-DESIGN.md section 3.4, 3.5).

`try closure_in(arena, fn [copy k, move buf](x: i32) -> i32 { ... })` gives an
`own fn(i32) -> i32`: an owning callable whose environment is charged to the
named arena, so creation is fallible and `try` sits on the creating line.

Lowering is closed-world defunctionalisation, done once on the source tree so
that every backend (interpreter, native, Clang Wasm, Direct Wasm) sees only
ordinary records, enums, matches and direct calls:

- every `own fn(P...) -> R` signature becomes an enum `ClosureFn_k` whose
  variants are the closure literals created at that signature;
- each literal's environment is a record `ClosureEnv_n` of its captures and
  its body is lifted to `closure_body_n(captures..., params...)`;
- `closure_in(arena, literal)` becomes `closure_make_n(mut arena, captures...)`,
  which charges the environment's size to the arena (the fallible step) and
  builds the variant;
- a call `f(x)` through an `own fn` local becomes
  `closure_call_k(f, x)`, a match over the signature's variants.

Drop of the environment is the enum's own drop: `move` captures are owned
fields of the payload record and drop exactly once, in field (capture-list)
order, when the value's last owner goes out of scope.

The checker runs twice only when the program creates an escaping closure: a
probe pass types the original program (own fn values typed as such, capture
types recorded), then the rewritten program is checked with the full
ownership rules. Programs without `closure_in` take the single-pass path and
compile to byte-identical output.
"""
from frontend import Node, Parser, Ty, VOID, clone_ast

INTRINSIC = "closure_in"
ESCAPING_MODES = frozenset({"copy", "move"})


def is_own_function_type(ty):
    return ty is not None and ty.name == "fn" and ty.size == "own"


def own_function_type(params, result):
    """own fn(P...) -> R: an owning, escaping callable (code + environment)."""
    return Ty("fn", result, "own", tuple(params))


def nodes(roots):
    stack = list(roots)
    while stack:
        node = stack.pop()
        if not isinstance(node, Node):
            continue
        yield node
        stack.extend(node.children)
        for value in node.attrs.values():
            if isinstance(value, Node): stack.append(value)
            elif isinstance(value, list): stack.extend(v for v in value if isinstance(v, Node))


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


def check_two_pass(checker):
    """Probe-check the program, rewrite own fn away, and check the result."""
    from frontend import Checker
    tag(checker.program)
    pristine = clone_ast(checker.program)
    probe = Checker(checker.program)
    probe.escaping_probe = True
    probe.escaping_records = {"creations": {}, "calls": {}}
    diagnostics = probe.check() or arena_origins(probe) or implicit_copies(probe)
    if diagnostics:
        checker.__dict__.update(probe.__dict__)
        return diagnostics
    rewritten = rewrite(pristine, probe.escaping_records)
    final = Checker(rewritten)
    final.escaping_done = True
    diagnostics = final.check()
    keep = {key: value for key, value in checker.__dict__.items() if key not in final.__dict__}
    checker.__dict__.update(final.__dict__)
    checker.__dict__.update(keep)
    return diagnostics


# ----------------------------------------------------------------- probe pass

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
                     "Escaping environments are arena-backed in this slice; pass the arena that owns them.")
    captures = []
    seen = set()
    for capture in literal.attrs["captures"]:
        mode = capture.attrs["mode"]
        if capture.value in seen:
            checker.fail("E235", f"Duplicate capture {capture.value}", capture)
        seen.add(capture.value)
        if not any(capture.value in scope for scope in checker.scopes):
            checker.fail("E235", f"Capture {capture.value} is not a local of the enclosing function", capture,
                         "Only enclosing locals and parameters can be captured.")
        if mode not in ESCAPING_MODES:
            checker.fail("E232", f"An escaping closure cannot capture with {mode}", capture,
                         "Escaping closures own their environment: capture with copy or move.")
        ty = checker.lookup(capture.value, capture).ty
        # An own fn is an owner even while the probe types it as plain data.
        owner = checker.owns_value(ty) or _mentions_own(ty)
        if mode == "copy" and owner:
            checker.fail("E232", f"Cannot copy-capture owner {capture.value}", capture, "Capture it with move.")
        if mode == "move" and _mentions_signature(ty, literal):
            checker.fail("E232", f"A closure cannot own {capture.value}, a closure of its own signature", capture,
                         "The environment would contain itself; call it before creating this closure or pass it as an argument.")
        if mode == "move" and not owner:
            checker.fail("E232", f"move capture of {capture.value} needs an owner", capture, "Capture it with copy.")
        captures.append((capture.value, mode, ty))
    params = literal.attrs["params"]
    declared = seen | {p.value for p in params}
    for p in params:
        if p.value in seen:
            checker.fail("E235", f"Closure parameter {p.value} shadows a capture", p)
    declared |= {m.value for m in nodes(literal.children) if m.kind in {"bind", "for"} and isinstance(m.value, str)}
    for m in nodes(literal.children):
        if m.kind == "name" and m.value not in declared and any(m.value in scope for scope in checker.scopes):
            checker.fail("E229", f"Closure uses {m.value} without capturing it", m,
                         f"Add it to the capture list, e.g. [copy {m.value}].")
    _check_body(checker, literal, captures)
    for value, mode, ty in captures:
        if mode == "move":
            # The environment takes the owner; the probe consumes it like a move argument.
            checker.expr(Node("prefix", literal.token, "move", [Node("name", literal.token, value)]))
    ty = own_function_type(tuple(p.attrs["type"] for p in params), literal.attrs["return"])
    checker.escaping_records["creations"][n.attrs["escaping_id"]] = {
        "captures": captures, "type": ty}
    return Ty("error", ty)


def _check_body(checker, literal, captures):
    """Type the body as the lifted function will see it, so calls through own
    fn values and nested creations inside it are recorded for the rewrite."""
    from frontend import Binding, Fault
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
        if checker.ret != VOID and not checker.returns(literal.children):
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
        checker.expect_type(want, checker.expr(arg), arg)
    checker.escaping_records["calls"][n.attrs["escaping_id"]] = ty
    return ty.elem


def _position(node):
    return (node.token.line, node.token.col)


def _arena_names(expression):
    """Names passed as Arena arguments inside an expression: the value's origin."""
    names = set()
    for node in nodes([expression]):
        if node.kind == "call":
            for arg in node.children[1:]:
                target = arg.children[0] if arg.kind == "prefix" and arg.value == "mut" and arg.children else arg
                if target.kind == "name" and target.attrs.get("resolved") == Ty("Arena"):
                    names.add(target.value)
    return names


def _yields_own(expression):
    ty = expression.attrs.get("resolved")
    if ty is not None and ty.name == "error":
        ty = ty.elem
    return is_own_function_type(ty)


def arena_origins(probe):
    """E230: a closure is used after the arena holding its environment is reset.

    The origin of an own fn local is every arena named in its initialiser
    (closure_in's arena, or an Arena argument of the call that returned it).
    Within one function, in source order, a call through the local after
    arena_reset of one of its origins is rejected. Branches and loops are
    approximated by source order, which only ever rejects more.
    """
    from frontend import Fault
    diagnostics = []
    for fn in probe.program.children:
        if fn.kind not in {"fn", "test"}:
            continue
        origins, resets, uses = {}, [], []
        for node in nodes(fn.children):
            if node.kind == "bind" and node.children and isinstance(node.value, str):
                init = node.children[0]
                if _yields_own(init) or any(_yields_own(n) for n in nodes([init]) if n.kind == "call"):
                    origins[node.value] = _arena_names(init)
            elif node.kind == "call" and node.children and node.children[0].kind == "name":
                head = node.children[0]
                if head.value == "arena_reset" and len(node.children) > 1:
                    arg = node.children[1]
                    target = arg.children[0] if arg.kind == "prefix" and arg.children else arg
                    if target.kind == "name":
                        resets.append((_position(node), target.value))
                elif is_own_function_type(head.attrs.get("resolved")):
                    uses.append((_position(node), head.value, node))
        for where, name, node in uses:
            for reset_at, space in resets:
                if reset_at < where and space in origins.get(name, ()):
                    diagnostics.append(Fault("E230", f"Closure {name} is used after its arena {space} was reset",
                                             node.token).diagnostic)
                    break
    return diagnostics


def implicit_copies(probe):
    """E160: an own fn is an owner, so a plain use that would copy it is rejected.

    Allowed: calling it, `move f`, `ref f`, and passing it to a read-only
    `ref` parameter. The rewrite turns an environment of only copy captures
    into plain data, so this is where the owner rule is kept for those.
    """
    from frontend import Fault
    diagnostics = []
    for fn in probe.program.children:
        if fn.kind not in {"fn", "test"}:
            continue
        allowed = set()
        for node in nodes(fn.children):
            if node.kind == "call" and node.children:
                head = node.children[0]
                allowed.add(id(head))
                declaration = probe.functions.get(head.value) if head.kind == "name" else None
                if declaration is not None and declaration.kind == "fn":
                    for param, arg in zip(declaration.attrs.get("params", ()), node.children[1:]):
                        if param.attrs.get("readonly"):
                            allowed.add(id(arg))
            elif node.kind == "prefix" and node.value in {"move", "ref"} and node.children:
                allowed.add(id(node.children[0]))
        for node in nodes(fn.children):
            if (node.kind == "name" and id(node) not in allowed
                    and is_own_function_type(node.attrs.get("resolved"))):
                diagnostics.append(Fault("E160", f"Using {node.value} would copy an owning closure",
                                         node.token, f"Write move {node.value} or ref {node.value}.").diagnostic)
    return diagnostics


# --------------------------------------------------------------------- rewrite

def _spell(ty):
    """Source spelling of a type for synthesised declarations."""
    if is_own_function_type(ty):
        raise ValueError("own fn must be renamed before spelling")
    return str(ty)


class _Rewriter:
    def __init__(self, program, records):
        self.program = program
        self.records = records
        self.signatures = {}      # own fn Ty -> enum name
        self.variants = {}        # enum name -> [(variant, env, captures)]
        self.decls = []

    def enum_for(self, ty):
        if ty not in self.signatures:
            name = f"ClosureFn_{len(self.signatures)}"
            self.signatures[ty] = name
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
        for node in nodes(self.program.children):
            for key, value in list(node.attrs.items()):
                if isinstance(value, Ty):
                    node.attrs[key] = self.rename(value)

    def run(self):
        creations = []
        calls = []
        for node in nodes(self.program.children):
            if node.kind == "call" and node.attrs.get("escaping_id") in self.records["creations"]:
                creations.append(node)
            elif node.kind == "call" and node.attrs.get("escaping_id") in self.records["calls"]:
                calls.append(node)
        for number, node in enumerate(sorted(creations, key=lambda n: n.attrs["escaping_id"])):
            self.creation(node, number)
        for node in calls:
            self.call(node)
        for node in nodes(self.program.children):
            node.attrs.pop("escaping_id", None)
        self.rename_attrs()
        self.emit_enums()
        for node in self.decls:
            self.program.children.append(node)
        return self.program

    def creation(self, node, number):
        record = self.records["creations"][node.attrs["escaping_id"]]
        ty, captures = record["type"], record["captures"]
        enum = self.enum_for(ty)
        _, place, literal = node.children
        token = node.token
        env = f"ClosureEnv_{number}"
        variant = f"Closure_{number}"
        body = f"closure_body_{number}"
        self.variants[enum].append((variant, env, captures, number))
        # The lifted body: owned captures are borrowed from the environment.
        params = [Node("param", token, name, attrs=_param_attrs(self.rename(cty), mode == "move"))
                  for name, mode, cty in captures]
        params += [Node("param", p.token, p.value, attrs=_param_attrs(self.rename(p.attrs["type"]), False))
                   for p in literal.attrs["params"]]
        self.decls.append(Node("fn", literal.token, body, literal.children,
                               {"params": params, "return": self.rename(literal.attrs["return"]),
                                "using": None, "constraints": [], "closure": True}))
        fields = "\n".join(f"    {name}: {_spell(self.rename(cty))}" for name, _, cty in captures)
        self.decls.extend(_parse(f"type {env} {{\n{fields}\n}}\n"))
        size = _environment_bytes([cty for _, _, cty in captures])
        capture_params = "".join(f", {name}: {_spell(self.rename(cty))}" for name, _, cty in captures)
        values = ", ".join(f"{name}: {'move ' if mode == 'move' else ''}{name}" for name, mode, _ in captures)
        self.decls.extend(_parse(
            f"fn closure_make_{number}(space: mut Arena{capture_params}) -> !{enum} {{\n"
            f"    let environment = try arena_reserve(mut space, u8, {size})\n"
            f"    return {enum}.{variant}({env}{{{values}}})\n"
            f"}}\n"))
        arguments = [place if place.kind == "prefix" and place.value == "mut"
                     else Node("prefix", place.token, "mut", [place])]
        for name, mode, _ in captures:
            value = Node("name", token, name)
            arguments.append(Node("prefix", token, "move", [value]) if mode == "move" else value)
        node.children = [Node("name", node.children[0].token, f"closure_make_{number}"), *arguments]
        node.attrs.pop("escaping_id", None)

    def call(self, node):
        ty = self.records["calls"][node.attrs["escaping_id"]]
        enum = self.enum_for(ty)
        head = node.children[0]
        node.children = [Node("name", head.token, f"closure_call_{enum[len('ClosureFn_'):]}"),
                         Node("name", head.token, head.value), *node.children[1:]]
        node.attrs.pop("escaping_id", None)

    def emit_enums(self):
        for ty, enum in self.signatures.items():
            variants = self.variants[enum]
            if not variants:
                # A signature named but never created still needs a type; it has no values.
                self.decls.extend(_parse(f"enum {enum} {{\n    Unreachable\n}}\n"))
                continue
            listing = "\n".join(f"    {variant}({env})" for variant, env, _, _ in variants)
            self.decls.extend(_parse(f"enum {enum} {{\n{listing}\n}}\n"))
            index = enum[len("ClosureFn_"):]
            params = "".join(f", a{i}: {_spell(self.rename(p))}" for i, p in enumerate(ty.args))
            forwarded = ", ".join(f"a{i}" for i in range(len(ty.args)))
            result = "" if ty.elem == VOID else f" -> {_spell(self.rename(ty.elem))}"
            arms = []
            for variant, env, captures, number in variants:
                pieces = [f"environment.{name}" for name, _, _ in captures]
                if forwarded: pieces.append(forwarded)
                call = f"closure_body_{number}({', '.join(pieces)})"
                arms.append(f"        {enum}.{variant}(environment) {{ return {call} }}"
                            if ty.elem != VOID else
                            f"        {enum}.{variant}(environment) {{ {call} }}")
            self.decls.extend(_parse(
                f"fn closure_call_{index}(f: ref {enum}{params}){result} {{\n"
                f"    match borrow f {{\n" + "\n".join(arms) + "\n    }\n"
                + ("" if ty.elem == VOID else "") + "}\n"))


_SCALAR_BYTES = {"bool": 1, "u8": 1, "i32": 4, "u32": 4, "f32": 4,
                 "i64": 8, "u64": 8, "usize": 8, "f64": 8}


def _environment_bytes(types):
    """Bytes charged to the arena: each capture at its scalar width, owners and
    descriptors at three words, aligned to 8; at least one word so an empty
    environment still has a distinct charge."""
    total = 0
    for ty in types:
        width = _SCALAR_BYTES.get(ty.name, 24)
        align = min(width, 8)
        total = (total + align - 1) // align * align + width
    return max(8, (total + 7) // 8 * 8)


def _param_attrs(ty, readonly):
    attrs = {"type": ty, "mutable": False, "comptime": False}
    if readonly:
        attrs["readonly"] = True
    return attrs


def _parse(text):
    parser = Parser(text)
    program = parser.program()
    if parser.diagnostics:
        raise ValueError(f"synthesised closure declaration does not parse: {parser.diagnostics[0]}\n{text}")
    return program.children


def rewrite(program, records):
    return _Rewriter(program, records).run()
