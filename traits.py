"""Static traits, slice 1: declarations, impls and direct-call dispatch.

An impl method becomes an ordinary function named Trait__Type__method before
module resolution, so every later pass and every backend sees plain functions
and direct calls. See docs/TRAITS-DESIGN.md (branch docs/design-traits).
"""
from frontend import Diagnostic, Fault, Node, Ty


def parse_trait(parser, token):
    name = parser.ident()
    if parser.t.text != "{":
        raise Fault("E220", "Malformed trait declaration: supertraits and trait parameters are not supported yet", parser.t)
    parser.expect("{")
    methods = []
    while parser.t.text != "}" and parser.t.kind != "eof":
        if parser.t.text != "fn":
            raise Fault("E220", "A trait body contains only method signatures", parser.t)
        parser.in_trait = True
        try: methods.append(parser.decl())
        finally: parser.in_trait = False
        params = methods[-1].attrs["params"]
        if not params or params[0].attrs["type"] != Ty("Self") or params[0].attrs["comptime"]:
            raise Fault("E220", "A trait method takes Self as its first parameter; associated functions are not supported yet", methods[-1].token)
        parser.accept(";")
    parser.expect("}")
    return Node("trait", token, name.text, methods)


def parse_impl(parser, token):
    if parser.t.text == "(":
        raise Fault("E220", "Malformed impl declaration: generic impls are not supported yet", parser.t)
    trait = parser.ident()
    parser.expect("for")
    self_type = parser.typ()
    if parser.t.text != "{":
        raise Fault("E220", "Malformed impl declaration: expected a method block", parser.t)
    parser.expect("{")
    methods = []
    while parser.t.text != "}" and parser.t.kind != "eof":
        if parser.t.text != "fn":
            raise Fault("E220", "An impl body contains only methods", parser.t)
        methods.append(parser.decl())
    parser.expect("}")
    return Node("impl", token, trait.text, methods, {"self_type": self_type})


def parse_bound(parser, bounds):
    name = parser.ident()
    parser.expect(":")
    traits = bounds.setdefault(name.text, [])
    traits.append(parser.ident().text)
    while parser.accept("+"): traits.append(parser.ident().text)


def _subst(ty, self_type):
    if ty is None: return None
    if ty == Ty("Self"): return self_type
    return Ty(ty.name, _subst(ty.elem, self_type), ty.size, tuple(_subst(a, self_type) for a in ty.args))


def _shape(fn, self_type, skip=0):
    params = [(_subst(p.attrs["type"], self_type), p.attrs["mutable"], bool(p.attrs.get("readonly")),
               p.attrs["comptime"]) for p in fn.attrs["params"][skip:]]
    return params, _subst(fn.attrs["return"], self_type), fn.attrs["using"]


def expand(nodes, diagnostics, attrs):
    """Check one module's traits and impls and replace them with functions.

    An impl of a trait this module does not declare is left pending in
    attrs: only module resolution knows which declaration the name imports.
    """
    def report(code, message, token): diagnostics.append(Diagnostic(code, message, token, ""))
    traits, local_types = {}, set()
    for n in nodes:
        if n.kind in {"type", "enum", "context"}: local_types.add(n.value)
        if n.kind != "trait": continue
        seen = set()
        for m in n.children:
            if m.value in seen: report("E220", f"Trait {n.value} declares {m.value} twice", m.token)
            seen.add(m.value)
        if n.value in traits: report("E220", f"Duplicate trait {n.value}", n.token)
        traits[n.value] = n
    out, implemented = [], set()
    for n in nodes:
        if n.kind == "trait":
            # One generic dispatcher per method types calls on a bounded
            # parameter; lowering replaces each call with the concrete impl.
            for m in n.children:
                self_param = Node("param", m.token, "Self", attrs={"type": Ty("Type"), "mutable": False, "comptime": True})
                out.append(Node("fn", m.token, f"{n.value}__{m.value}", [], {
                    "params": [self_param, *m.attrs["params"]], "return": m.attrs["return"],
                    "using": m.attrs["using"], "constraints": [], "trait_dispatch": (n.value, m.value)}))
            continue
        if n.kind == "fn":
            generic = {p.value for p in n.attrs["params"] if p.attrs["comptime"] and p.attrs["type"] == Ty("Type")}
            for name, bound in n.attrs.get("bounds", {}).items():
                if name not in generic:
                    report("E220", f"Bound on {name}, which is not a compile-time type parameter", n.token)
        if n.kind != "impl":
            out.append(n); continue
        trait, self_type = traits.get(n.value), n.attrs["self_type"]
        if self_type != Ty(self_type.name) or self_type.name == "Self":
            report("E220", "An impl head is a named type", n.token); continue
        key = (n.value, self_type.name)
        if key in implemented:
            report("E226", f"Conflicting impls of {n.value} for {self_type.name}", n.token); continue
        implemented.add(key)
        if trait is None:
            pending, seen = [], set()
            for m in n.children:
                if m.value in seen: report("E222", f"Impl provides {m.value} twice", m.token); continue
                seen.add(m.value)
                for p in m.attrs["params"]: p.attrs["type"] = _subst(p.attrs["type"], self_type)
                m.attrs["return"] = _subst(m.attrs["return"], self_type)
                m.attrs["trait_pending"] = m.value
                m.value = f"{n.value}__{self_type.name}__{m.value}"
                pending.append(m); out.append(m)
            attrs.setdefault("pending_impls", []).append((n.value, self_type, n.token, pending))
            continue
        required = {m.value: m for m in trait.children}
        provided = {}
        for m in n.children:
            if m.value in provided or m.value not in required:
                report("E222", f"Trait {n.value} has no method {m.value}" if m.value not in required
                       else f"Impl provides {m.value} twice", m.token)
                continue
            provided[m.value] = m
        missing = [name for name in required if name not in provided]
        if missing:
            report("E222", f"Impl of {n.value} for {self_type.name} is missing {', '.join(missing)}", n.token)
        for name, m in provided.items():
            if _shape(m, self_type) != _shape(required[name], self_type):
                report("E221", f"{name} does not match the signature in trait {n.value}", m.token); continue
            for p in m.attrs["params"]: p.attrs["type"] = _subst(p.attrs["type"], self_type)
            m.attrs["return"] = _subst(m.attrs["return"], self_type)
            m.attrs["trait_impl"] = (n.value, name)
            m.value = f"{n.value}__{self_type.name}__{name}"
            out.append(m)
    if traits: attrs["traits"] = traits
    return out


def index(checker):
    """Impl and dispatcher tables, built once module resolution is done."""
    methods, dispatch, heads = {}, {}, {}
    for fn in checker.functions.values():
        if "trait_pending" in fn.attrs:
            checker.diagnostics.append(Diagnostic("E220", f"Unknown trait in impl method {fn.value}", fn.token, ""))
        tag = fn.attrs.get("trait_impl")
        if tag:
            methods.setdefault(tag[1], []).append(fn)
            # Coherence is per program and per resolved declaration: one impl
            # of a trait for a type, whichever module wrote it.
            head = (tag[0], fn.attrs["params"][0].attrs["type"], tag[1])
            if head in heads:
                checker.diagnostics.append(Diagnostic("E226", f"Conflicting impls of {tag[0]} for {head[1]}", fn.token, ""))
            heads[head] = fn
        tag = fn.attrs.get("trait_dispatch")
        if tag: dispatch[tag] = fn
    return methods, dispatch


def implements(checker, trait, ty):
    return any(fn.attrs["trait_impl"][0] == trait and fn.attrs["params"][0].attrs["type"] == ty
               for fns in checker.trait_methods.values() for fn in fns)


def impl_for(checker, tag, ty, site):
    trait, method = tag
    for fn in checker.trait_methods.get(method, []):
        if fn.attrs["trait_impl"][0] == trait and fn.attrs["params"][0].attrs["type"] == ty: return fn.value
    raise Fault("E223", f"{ty} does not implement {trait}", site)


def check_bound(checker, fn, param, ty, site):
    """A call proves every bound of the callee for its type argument."""
    for trait in fn.attrs.get("bounds", {}).get(param.value, []):
        if ty.name in checker.generics:
            proven = trait in checker.current.attrs.get("bounds", {}).get(ty.name, [])
        else:
            proven = implements(checker, trait, ty)
        if not proven: checker.fail("E223", f"{ty} does not implement {trait}", site)


def resolve_call(checker, n):
    """Rewrite x.method(args) or Trait.method(x, args) to a direct call."""
    callee = n.children[0]
    method = callee.value
    dispatch = {trait: fn for (trait, name), fn in checker.trait_dispatch.items() if name == method}
    # Only traits the calling module declares or imports provide methods.
    scope = n.attrs.get("trait_scope")
    if scope is not None: dispatch = {trait: fn for trait, fn in dispatch.items() if trait in scope}
    if not dispatch: return
    owner = callee.children[0]
    qualified = owner.kind == "name" and owner.value in dispatch and not any(owner.value in s for s in checker.scopes)
    if qualified:
        dispatch = {owner.value: dispatch[owner.value]}
        operands = n.children[1:]
    else:
        if method in checker.functions: return
        operands = [owner, *n.children[1:]]
    if not operands: checker.fail("E220", f"Trait method {method} needs a receiver", n)
    receiver = operands[0]
    value = receiver.children[0] if receiver.kind == "prefix" and receiver.value == "mut" else receiver
    actual = checker.expr(value)
    if actual.name in checker.generics:
        bounds = checker.current.attrs.get("bounds", {}).get(actual.name)
        if bounds is None: return
        found = [trait for trait in bounds if trait in dispatch]
        if not found: checker.fail("E225", f"{method} is not provided by the bounds of {actual.name}", n)
        if len(found) > 1: checker.fail("E224", f"Ambiguous method {method}: qualify with the trait name", n)
        n.children = [Node("name", callee.token, dispatch[found[0]].value),
                      Node("name", callee.token, actual.name), *operands]
        return
    matches = [fn for fn in checker.trait_methods.get(method, [])
               if fn.attrs["trait_impl"][0] in dispatch and fn.attrs["params"][0].attrs["type"] == actual]
    if not matches: checker.fail("E223", f"{actual} does not implement {' or '.join(sorted(dispatch))}", n)
    if len(matches) > 1: checker.fail("E224", f"Ambiguous method {method}: qualify with the trait name", n)
    n.children = [Node("name", callee.token, matches[0].value), *operands]
