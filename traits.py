"""Static traits, slice 1: declarations, impls and direct-call dispatch.

An impl method becomes an ordinary function named Trait__Type__method before
module resolution, so every later pass and every backend sees plain functions
and direct calls. See docs/TRAITS-DESIGN.md (branch docs/design-traits).
"""
import re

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
    generics, bounds = [], {}
    if parser.accept("("):
        # impl(comptime T: Type) Trait for Wrapper(T): the parameters of a generic impl.
        while True:
            parser.expect("comptime")
            name = parser.ident()
            parser.expect(":")
            if parser.typ() != Ty("Type"):
                raise Fault("E220", "An impl parameter is a compile-time type: comptime T: Type", name)
            generics.append(name)
            if not parser.accept(","): break
        parser.expect(")")
    trait = parser.ident()
    parser.expect("for")
    self_type = parser.typ()
    if parser.accept("where"):
        parse_bound(parser, bounds)
        while parser.accept(","): parse_bound(parser, bounds)
    if parser.t.text != "{":
        raise Fault("E220", "Malformed impl declaration: expected a method block", parser.t)
    parser.expect("{")
    methods = []
    while parser.t.text != "}" and parser.t.kind != "eof":
        if parser.t.text != "fn":
            raise Fault("E220", "An impl body contains only methods", parser.t)
        methods.append(parser.decl())
    parser.expect("}")
    return Node("impl", token, trait.text, methods, {"self_type": self_type, "generics": generics, "bounds": bounds})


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


def source_name(name):
    """The spelling the programmer wrote: module prefixes never reach a diagnostic."""
    return re.sub(r"\bm\d+__", "", str(name))


def impl_self_type(fn):
    """The Self type of an impl method: its first runtime parameter."""
    return next(p.attrs["type"] for p in fn.attrs["params"] if not p.attrs["comptime"])


def impl_parameters(fn):
    return [p.value for p in fn.attrs["params"] if p.attrs["comptime"]]


def unify(pattern, ty, variables, found):
    """Bind the impl parameters in pattern so that it equals ty, or return None."""
    if pattern is None or ty is None: return found if pattern is ty else None
    if pattern.name in variables:
        if found.setdefault(pattern.name, ty) != ty: return None
        return found
    if pattern.name != ty.name or pattern.size != ty.size or len(pattern.args) != len(ty.args): return None
    if unify(pattern.elem, ty.elem, variables, found) is None: return None
    for a, b in zip(pattern.args, ty.args):
        if unify(a, b, variables, found) is None: return None
    return found


def match_impl(checker, fn, ty):
    """The impl's type arguments for ty, or None when the impl is for another type."""
    parameters = impl_parameters(fn)
    if not parameters: return {} if impl_self_type(fn) == ty else None
    # A concrete generic record is an instance name; match on its application.
    for (name, arguments), instance in checker.data.instances.items():
        if instance == ty:
            ty = Ty(name, args=arguments); break
    return unify(impl_self_type(fn), ty, set(parameters), {})


def show(checker, ty):
    """A type as the programmer wrote it."""
    return source_name(checker.data.display_type(ty, None) if isinstance(ty, Ty) else ty)


def _generic_head(head, generics):
    """A generic impl head is one constructor applied to each parameter once."""
    operands = [head.elem] if head.name == "buffer" and head.elem is not None else list(head.args)
    return (head.size is None and bool(operands) and all(o == Ty(o.name) for o in operands)
            and sorted(o.name for o in operands) == sorted(generics))


def _finish_method(m, impl, head):
    """Turn one impl method into the function Trait__Type__method."""
    for p in m.attrs["params"]: p.attrs["type"] = _subst(p.attrs["type"], head)
    m.attrs["return"] = _subst(m.attrs["return"], head)
    m.attrs["params"] = [Node("param", g, g.text, attrs={"type": Ty("Type"), "mutable": False, "comptime": True})
                         for g in impl.attrs["generics"]] + m.attrs["params"]
    if impl.attrs["bounds"]:
        merged = m.attrs.setdefault("bounds", {})
        for name, traits in impl.attrs["bounds"].items(): merged.setdefault(name, []).extend(traits)
    m.value = f"{impl.value}__{head.name}__{m.value}"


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
        generics = [g.text for g in n.attrs["generics"]]
        if generics:
            if len(set(generics)) != len(generics) or not _generic_head(self_type, generics):
                report("E220", "A generic impl head is one type constructor applied to each impl parameter once, as in Wrapper(T)", n.token); continue
            unknown = [name for name in n.attrs["bounds"] if name not in generics]
            if unknown: report("E220", f"Bound on {unknown[0]}, which is not a parameter of this impl", n.token); continue
        elif n.attrs["bounds"]:
            report("E220", "Only a generic impl takes bounds", n.token); continue
        elif self_type != Ty(self_type.name) or self_type.name == "Self":
            report("E220", "An impl head is a named type; a generic impl declares its parameters: impl(comptime T: Type)", n.token); continue
        key = (n.value, self_type.name)
        if key in implemented:
            report("E226", f"Conflicting impls of {n.value} for {self_type}", n.token); continue
        implemented.add(key)
        if trait is None:
            pending, seen = [], set()
            for m in n.children:
                if m.value in seen: report("E222", f"Impl provides {m.value} twice", m.token); continue
                seen.add(m.value)
                m.attrs["trait_pending"] = m.value
                _finish_method(m, n, self_type)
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
            report("E222", f"Impl of {n.value} for {self_type} is missing {', '.join(missing)}", n.token)
        for name, m in provided.items():
            if _shape(m, self_type) != _shape(required[name], self_type):
                report("E221", f"{name} does not match the signature in trait {n.value}", m.token); continue
            m.attrs["trait_impl"] = (n.value, name)
            _finish_method(m, n, self_type)
            out.append(m)
    if traits: attrs["traits"] = traits
    return out


def index(checker):
    """Impl and dispatcher tables, built once module resolution is done."""
    methods, dispatch, heads = {}, {}, {}
    for fn in checker.functions.values():
        if "trait_pending" in fn.attrs:
            checker.diagnostics.append(Diagnostic("E220", f"Unknown trait in impl method {fn.attrs['trait_pending']}", fn.token, ""))
        tag = fn.attrs.get("trait_impl")
        if tag:
            methods.setdefault(tag[1], []).append(fn)
            # Coherence is per program and per resolved declaration: one impl
            # of a trait for a type, whichever module wrote it.
            # A generic impl owns its whole constructor, whatever it names its parameters.
            head = (tag[0], impl_self_type(fn).name if impl_parameters(fn) else impl_self_type(fn), tag[1])
            if head in heads:
                checker.diagnostics.append(Diagnostic("E226", f"Conflicting impls of {source_name(tag[0])} for {show(checker, impl_self_type(fn))}", fn.token, ""))
            heads[head] = fn
        tag = fn.attrs.get("trait_dispatch")
        if tag: dispatch[tag] = fn
    return methods, dispatch


def implements(checker, trait, ty):
    """True when ty has an impl of trait whose own bounds hold for ty's arguments."""
    if ty.name in checker.generics:
        return trait in checker.current.attrs.get("bounds", {}).get(ty.name, [])
    for fns in checker.trait_methods.values():
        for fn in fns:
            if fn.attrs["trait_impl"][0] != trait: continue
            found = match_impl(checker, fn, ty)
            if found is None: continue
            return all(implements(checker, bound, found[name])
                       for name, bounds in fn.attrs.get("bounds", {}).items() if name in found for bound in bounds)
    return False


def impl_for(checker, tag, ty, site):
    """The impl function of a trait method for a concrete type, with its type arguments."""
    trait, method = tag
    for fn in checker.trait_methods.get(method, []):
        if fn.attrs["trait_impl"][0] != trait: continue
        found = match_impl(checker, fn, ty)
        if found is not None: return fn.value, found
    raise Fault("E223", f"{show(checker, ty)} does not implement {source_name(trait)}", site)


def check_bound(checker, fn, param, ty, site):
    """A call proves every bound of the callee for its type argument."""
    for trait in fn.attrs.get("bounds", {}).get(param.value, []):
        if not implements(checker, trait, ty):
            checker.fail("E223", f"{show(checker, ty)} does not implement {source_name(trait)}", site)


def _type_node(ty, token, site):
    """Spell a type as the call-shaped operand a compile-time parameter takes."""
    if ty == Ty(ty.name): return Node("name", token, ty.name)
    if ty.name == "buffer" and ty.size is None:
        return Node("call", token, children=[Node("name", token, "Buffer"), _type_node(ty.elem, token, site)])
    if ty.args and ty.elem is None and ty.size is None:
        return Node("call", token, children=[Node("name", token, ty.name), *(_type_node(a, token, site) for a in ty.args)])
    raise Fault("E220", f"{source_name(ty)} cannot be the type argument of a generic impl yet", site.token)


def resolve_call(checker, n):
    """Rewrite Trait.method(x, args) to a direct call; x.method(args) is rejected."""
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
        named = " or ".join(sorted(f"{source_name(trait)}.{method}(value)" for trait in dispatch))
        checker.fail("E228", f"A trait method is called through its trait: {named}", n,
                     "value.method() is not a trait call form.")
    if not operands: checker.fail("E220", f"Trait method {method} needs a receiver", n)
    receiver = operands[0]
    value = receiver.children[0] if receiver.kind == "prefix" and receiver.value == "mut" else receiver
    actual = checker.expr(value)
    if actual.name in checker.generics:
        bounds = checker.current.attrs.get("bounds", {}).get(actual.name)
        if bounds is None: return
        found = [trait for trait in bounds if trait in dispatch]
        if not found: checker.fail("E225", f"{method} is not provided by the bounds of {actual.name}", n)
        n.children = [Node("name", callee.token, dispatch[found[0]].value),
                      Node("name", callee.token, actual.name), *operands]
        return
    matches = [(fn, found) for fn in checker.trait_methods.get(method, []) if fn.attrs["trait_impl"][0] in dispatch
               for found in [match_impl(checker, fn, actual)] if found is not None]
    if not matches:
        checker.fail("E223", f"{show(checker, actual)} does not implement {' or '.join(sorted(map(source_name, dispatch)))}", n)
    fn, found = matches[0]
    # A generic impl is an ordinary generic function: pass its type arguments explicitly.
    types = [_type_node(found[name], callee.token, n) for name in impl_parameters(fn)]
    n.children = [Node("name", callee.token, fn.value), *types, *operands]
