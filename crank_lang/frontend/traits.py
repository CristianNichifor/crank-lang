"""Static traits: declarations, impls and direct-call dispatch.

An impl method becomes an ordinary function named Trait__Type__method before
module resolution, so every later pass and every backend sees plain functions
and direct calls. See SPEC.md, "Static traits".
"""
import copy
import re

from crank_lang.frontend.frontend import Diagnostic, Fault, Node, NUMBERS, Ty, VOID, forget_declaration
from crank_lang.ir.stable_names import StableNames


def trait_path(parser):
    """Name, or namespace.Name bound by a collection import; module resolution reads the dot."""
    name = parser.ident().text
    return f"{name}.{parser.ident().text}" if parser.accept(".") else name


def parameter_example(name):
    """The supported declaration that stands in for a trait called name with a type parameter."""
    return f"trait {name} {{ type Item; fn read(self: ref Self) -> Item }}"


def parameter_hint(name):
    return ("Declare an associated type instead; each impl fixes it by the types its methods use. "
            f"For example: {parameter_example(name)}")


def parse_trait(parser, token):
    name = parser.ident()
    supers = []
    if parser.accept(":"):
        supers.append(trait_path(parser))
        while parser.accept("+"): supers.append(trait_path(parser))
    if parser.t.text != "{":
        # Only an opening bracket shows that parameters were meant.
        hint = parameter_hint(name.text) if parser.t.text in {"(", "<", "["} else ""
        raise Fault("E220", "Malformed trait declaration: trait parameters are not supported yet", parser.t, hint)
    parser.expect("{")
    methods, types = [], []
    while parser.t.text != "}" and parser.t.kind != "eof":
        if parser.t.text == "type":
            # An associated type: each impl fixes it by the types its methods use.
            parser.take(); types.append(parser.ident().text); parser.accept(";")
            continue
        if parser.t.text != "fn":
            raise Fault("E220", "A trait body contains only method signatures", parser.t)
        parser.in_trait = True
        try: methods.append(parser.decl())
        finally: parser.in_trait = False
        params = methods[-1].attrs["params"]
        # A function without a Self receiver is associated: called as Trait.f(Type).
        if not params or params[0].attrs["type"] != Ty("Self") or params[0].attrs["comptime"]:
            methods[-1].attrs["trait_associated"] = True
        parser.accept(";")
    parser.expect("}")
    return Node("trait", token, name.text, methods, {"supers": supers, "types": tuple(types)})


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
    trait = trait_path(parser)
    parser.expect("for")
    self_type = parser.typ()
    if parser.accept("where"):
        parse_bound(parser, bounds)
        while parser.accept(","): parse_bound(parser, bounds)
    if parser.t.text == "from":
        # impl Equal for Point from fields: the compiler writes the body; from and fields are contextual.
        parser.take()
        if parser.t.text != "fields":
            raise Fault("E220", "Malformed impl declaration: expected from fields", parser.t)
        parser.take(); parser.accept(";")
        return Node("impl", token, trait, [], {"self_type": self_type, "generics": generics, "bounds": bounds,
                                               "from_fields": True})
    if parser.t.text != "{":
        raise Fault("E220", "Malformed impl declaration: expected a method block", parser.t)
    parser.expect("{")
    methods = []
    while parser.t.text != "}" and parser.t.kind != "eof":
        if parser.t.text != "fn":
            raise Fault("E220", "An impl body contains only methods", parser.t)
        methods.append(parser.decl())
    parser.expect("}")
    return Node("impl", token, trait, methods, {"self_type": self_type, "generics": generics, "bounds": bounds})


def parse_bound(parser, bounds):
    name = parser.ident()
    parser.expect(":")
    traits = bounds.setdefault(name.text, [])
    traits.append(trait_path(parser))
    while parser.accept("+"): traits.append(trait_path(parser))


def _subst(ty, self_type):
    if ty is None: return None
    if ty == Ty("Self"): return self_type
    return Ty(ty.name, _subst(ty.elem, self_type), ty.size, tuple(_subst(a, self_type) for a in ty.args))


def _shape(fn, self_type, skip=0):
    params = [(_subst(p.attrs["type"], self_type), p.attrs["mutable"], bool(p.attrs.get("readonly")),
               p.attrs["comptime"]) for p in fn.attrs["params"][skip:]]
    return params, _subst(fn.attrs["return"], self_type), fn.attrs["using"]


def _same(have, want, names, bound):
    if have is None or want is None: return have is want
    if want.name in names and want.elem is None and not want.args:
        return bound.setdefault(want.name, have) == have
    return (have.name == want.name and have.size == want.size and len(have.args) == len(want.args)
            and _same(have.elem, want.elem, names, bound)
            and all(_same(a, b, names, bound) for a, b in zip(have.args, want.args)))


def conforms(have, want, names, bound):
    """An impl signature matches the trait's; each associated type is one type per impl."""
    (have_params, have_return, have_using), (want_params, want_return, want_using) = have, want
    return (have_using == want_using and len(have_params) == len(want_params)
            and all(a[1:] == b[1:] and _same(a[0], b[0], names, bound) for a, b in zip(have_params, want_params))
            and _same(have_return, want_return, names, bound))


def source_name(name):
    """The spelling the programmer wrote: module prefixes never reach a diagnostic."""
    return re.sub(r"\bm\d+__", "", str(name))


def _parameter_text(p, self_type=None):
    ty = p.attrs["type"] if self_type is None else _subst(p.attrs["type"], self_type)
    mode = "mut " if p.attrs["mutable"] else "ref " if p.attrs.get("readonly") else ""
    return f"{'comptime ' if p.attrs['comptime'] else ''}{p.value}: {mode}{source_name(ty)}"


def signature_text(fn, name=None, self_type=None, skip=0):
    """A method signature as the source writes it; self_type, when given, replaces Self."""
    text = f"fn {name or fn.value}({', '.join(_parameter_text(p, self_type) for p in fn.attrs['params'][skip:])})"
    result = fn.attrs["return"] if self_type is None else _subst(fn.attrs["return"], self_type)
    if result is not None and result != VOID:
        text += f" -> {'mut ' if fn.attrs.get('mut_return') else ''}{source_name(result)}"
    using = fn.attrs.get("using")
    if isinstance(using, str): text += f" using {using}"
    elif isinstance(using, (list, tuple)) and using: text += " using " + ", ".join(map(str, using))
    return text


def _difference(have_fn, want_fn, self_type, names, fixed):
    """The first place where an impl method departs from the signature its trait requires."""
    (have, have_return, have_using), (want, want_return, want_using) = _shape(have_fn, self_type), _shape(want_fn, self_type)
    if len(have) != len(want):
        return f"it takes {len(have)} parameter{'' if len(have) == 1 else 's'} where the trait takes {len(want)}"
    for i, (a, b) in enumerate(zip(have, want)):
        if a[1:] != b[1:] or not _same(a[0], b[0], names, fixed):
            return (f"parameter {i + 1} is {_parameter_text(have_fn.attrs['params'][i])} where the trait has "
                    f"{_parameter_text(want_fn.attrs['params'][i])}")
    if not _same(have_return, want_return, names, fixed):
        spell = lambda ty: "nothing" if ty is None or ty == VOID else source_name(ty)
        return f"it returns {spell(have_return)} where the trait returns {spell(want_return)}"
    if have_using != want_using: return "its using clause differs from the trait's"
    return ""


def signature_mismatch(trait, name, have_fn, want_fn, self_type, names=(), fixed=None):
    """E221 that spells the required signature, the impl it is for and the first difference."""
    fixed = dict(fixed or {})
    already = ", ".join(f"{key} = {source_name(value)}" for key, value in fixed.items())
    hint = f"{trait}.{name} is declared as {signature_text(want_fn, name)}."
    difference = _difference(have_fn, want_fn, self_type, names, fixed)
    if difference: hint += f" In the impl for {source_name(self_type)}, {difference}."
    if already: hint += f" Other methods of this impl already fix {already}."
    return Diagnostic("E221", f"{name} does not match the signature in trait {trait}", have_fn.token, hint,
                      notes=((f"Trait {trait} declares {name} here", want_fn.token),))


def impl_self_type(fn):
    """The Self type of an impl function: the head of its impl."""
    return fn.attrs["trait_self"]


def impl_parameters(fn):
    """Only compiler-added parameters precede the method signature."""
    return [p.value for p in fn.attrs["params"] if p.attrs["comptime"] and not p.attrs.get("method_comptime")]


def _application(checker, ty):
    """A concrete generic record is an instance name; spell it as its application."""
    applied = checker.data.applications.get(ty.name) if ty.elem is None else None
    return ty if applied is None else Ty(applied[0], args=applied[1])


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
    return unify(impl_self_type(fn), _application(checker, ty), set(parameters), {})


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
    for p in m.attrs["params"]:
        p.attrs["type"] = _subst(p.attrs["type"], head)
        # Keep a method's own comptime operands in its signature. An empty
        # marker instead has a synthetic Self that module checking skips.
        if m.value and p.attrs["comptime"]: p.attrs["method_comptime"] = True
    m.attrs["return"] = _subst(m.attrs["return"], head)
    m.attrs["params"] = [Node("param", g, g.text, attrs={"type": Ty("Type"), "mutable": False, "comptime": True})
                         for g in impl.attrs["generics"]] + m.attrs["params"]
    # Module resolution rewrites trait names. Remember which bounds came
    # from the method so we can compare resolved identities afterwards.
    if m.attrs.get("bounds"):
        m.attrs["method_bound_counts"] = {name: len(bounds) for name, bounds in m.attrs["bounds"].items()}
    if impl.attrs["bounds"]:
        merged = m.attrs.setdefault("bounds", {})
        for name, traits in impl.attrs["bounds"].items(): merged.setdefault(name, []).extend(traits)
    m.attrs["trait_self"] = head
    m.attrs["trait_generic"] = bool(impl.attrs["generics"])
    m.value = f"{impl.value.replace('.', '__')}__{head.name}__{m.value}"


def _type_parameter(token, name):
    return Node("param", token, name, attrs={"type": Ty("Type"), "mutable": False, "comptime": True})


def _marker(impl, head):
    """An impl that provides no method still records that the type implements the trait.

    The marker is generic, so it is never specialised and reaches no backend.
    """
    m = Node("fn", impl.token, "", [], {"params": [_type_parameter(impl.token, "Self")], "return": VOID,
                                        "using": None, "constraints": []})
    _finish_method(m, impl, head)
    return m


DERIVABLE = {"Describe", "Equal", "Hash", "Ordered"}


def _lacks_equal(ty, decls, equal_types):
    """The named type inside ty that is declared here without an Equal impl, or None."""
    while ty is not None and ty.elem is not None and ty.name in {"array", "slice", "buffer"}: ty = ty.elem
    if ty is None or ty.name not in decls or ty.name in equal_types: return None
    # Generic data instances already compare structurally, as in Checker.user_equality.
    # An impl for the bare constructor would itself be invalid (E220).
    if ty.args and decls[ty.name].attrs.get("type_params"): return None
    return ty.name


def _may_call_equal(ty, decls, written):
    """Whether == on this type may call an equal() that is written, here or in the module of an imported type."""
    from crank_lang.frontend.frontend import _SCALAR_NAMES
    seen, pending = set(), [ty]
    while pending:
        ty = pending.pop()
        if ty is None or ty in seen or ty == VOID or ty.elem is not None or ty.args or ty.name in _SCALAR_NAMES or ty.name == "str": continue
        seen.add(ty)
        if ty.name in written or ty.name not in decls: return True
        pending += [part.attrs.get("type") for part in decls[ty.name].children]
    return False


def _equal_advice(name, owner, decls):
    """How a field of type name in owner can be compared. == does not apply to a distinct type, with or without an impl."""
    if decls[name].attrs.get("distinct"): return f"write equal() for {owner} by hand"
    return f"add impl Equal for {name} from fields, or write equal() by hand (only by hand if {name} holds a reference)"


def _distinct_advice(trait, name, decl):
    """What to write in place of from fields for a distinct type.

    A function and not an impl by hand: checking erases the type to its base, so the
    impls of two distinct types over one base conflict (E226)."""
    base = decl.children[0].attrs["type"]
    if trait == "Equal" and base in {Ty(number) for number in NUMBERS} | {Ty("bool")}:
        return f"Write fn same(a: ref {name}, b: ref {name}) -> bool {{ return {name}.unwrap(a) == {name}.unwrap(b) }}"
    return f"Write a function that reads the base with {name}.unwrap(value) or {name}.base(ref value)."


def _generic_equal_body(decl, head, trait, decls, sites, equal_types, report):
    """Use trait calls to check symbolic fields and preserve custom equality after specialization."""
    lines, missing = [], []
    parameters = {param.value for param in decl.attrs["type_params"]}

    def compare(left, right, label, token, ty):
        if ty.name not in parameters and not ty.args:
            # Fixed fields keep ordinary equality, including built-in scalar comparisons.
            absent = _lacks_equal(ty, decls, equal_types)
            if absent is not None:
                missing.append((label, absent, token))
            lines.append(f"if {left} != {right} {{ return false }}")
            return
        sites[len(lines) + 2] = (label, token)
        lines.append(f"if !{trait}.equal({left}, {right}) {{ return false }}")

    def fields(record, owner, left, right):
        for field in record.children:
            compare(f"{left}.{field.value}", f"{right}.{field.value}",
                    f"Field {field.value} of {owner}", field.token, field.attrs["type"])

    if decl.kind == "type":
        fields(decl, decl.value, "m00__self", "m00__other")
        lines.append("return true")
    else:
        lines.append("match borrow m00__self {")
        for variant in decl.children:
            tag = f"{head}.{variant.value}"
            payload = variant.attrs["type"]
            left = "" if payload == VOID else "(m00__left)"
            right = "" if payload == VOID else "(m00__right)"
            lines.append(f"{tag}{left} {{ match borrow m00__other {{ {tag}{right} {{")
            if "named_fields" in variant.attrs:
                fields(decls[payload.name], f"{decl.value}.{variant.value}", "m00__left", "m00__right")
            elif payload != VOID:
                compare("m00__left", "m00__right", f"Variant {decl.value}.{variant.value}", variant.token, payload)
            lines.append("return true }")
            if len(decl.children) > 1: lines.append("_ { return false }")
            lines.append("} }")
        lines.append("}")
    for label, absent, token in missing:
        report("E237", f"{label} has type {absent}, which does not implement Equal; "
                       + _equal_advice(absent, decl.value, decls), token)
    return None if missing else "\n".join(lines)


def _equal_body(decl, head, decls, equal_types, report, written=frozenset()):
    """The text of equal() for a record or enum, or None after reporting E237."""
    name = str(head)
    def field_check(owner, field):
        missing = _lacks_equal(field.attrs["type"], decls, equal_types)
        if missing is not None:
            report("E237", f"Field {field.value} of {owner} has type {missing}, which does not implement Equal; "
                           + _equal_advice(missing, name, decls), field.token)
            return False
        return True
    if decl.kind == "type":
        fields = decl.children
        if not all([field_check(name, f) for f in fields]): return None
        compared = " and ".join(f"self.{f.value} == other.{f.value}" for f in fields) or "true"
        return f"return {compared}"
    arms, ok, custom = [], True, False
    for v in decl.children:
        payload, tag = v.attrs["type"], f"{name}.{v.value}"
        types = [f.attrs["type"] for f in decls[payload.name].children] if "named_fields" in v.attrs else [payload]
        custom = custom or any(_may_call_equal(t, decls, written) for t in types)
        if payload == VOID:
            left, right, compared = tag, tag, "true"
        elif "named_fields" in v.attrs:
            fields = decls[payload.name].children
            ok = all([field_check(f"{name}.{v.value}", f) for f in fields]) and ok
            left = tag + " { " + ", ".join(f"{f.value}: left_{f.value}" for f in fields) + " }"
            right = tag + " { " + ", ".join(f"{f.value}: right_{f.value}" for f in fields) + " }"
            compared = " and ".join(f"left_{f.value} == right_{f.value}" for f in fields)
        else:
            missing = _lacks_equal(payload, decls, equal_types)
            if missing is not None:
                report("E237", f"Variant {v.value} of {name} carries {missing}, which does not implement Equal; "
                               + _equal_advice(missing, name, decls), v.token)
                ok = False
            left, right, compared = f"{tag}(left)", f"{tag}(right)", "left == right"
        other = f"{right} {{ return {compared} }}" + (" _ { return false }" if len(decl.children) > 1 else "")
        arms.append(f"{left} {{ match other {{ {other} }} }}")
    if not ok: return None
    # No payload has a written equal(): the variant-then-payload walk is the built-in ==.
    if not custom: return "return self == other"
    return f"match self {{ {' '.join(arms)} }}"


def _ordered_body(decl, trait, decls, sites):
    """Emit one line per comparison so dispatch errors can point back to the field."""
    # E207 reserves mN__ names. A leading zero keeps locals distinct from
    # actual module symbols and avoids capturing namespaces like "left".
    lines = []

    def compare(parts):
        # Ties are defined by the ordering, including when a written less()
        # ignores part of a field. Do not substitute structural equality.
        for i, (left, right, label, token) in enumerate(parts):
            sites[len(lines) + 2] = (label, token)  # signature occupies line 1
            if i == len(parts) - 1:
                lines.append(f"return {trait}.less({left}, {right})")
            else:
                lines.append(f"if {trait}.less({left}, {right}) {{ return true }} "
                             f"if {trait}.less({right}, {left}) {{ return false }}")
        if not parts: lines.append("return false")

    def fields(record, owner, left, right):
        compare([(f"{left}.{f.value}", f"{right}.{f.value}", f"Field {f.value} of {owner}", f.token)
                 for f in record.children])

    if decl.kind == "type":
        fields(decl, decl.value, "m00__self", "m00__other")
        return "\n".join(lines)

    # Compute the right-hand ordinal once. A cross-product of nested matches
    # would generate quadratic code for enums with many variants.
    lines.append("mut m00__ordinal: u32 = 0 match borrow m00__other {")
    for index, variant in enumerate(decl.children):
        ignore = "" if variant.attrs["type"] == VOID else "(_)"
        lines.append(f"{decl.value}.{variant.value}{ignore} {{ m00__ordinal = {index} }}")
    lines.append("} match borrow m00__self {")
    for index, variant in enumerate(decl.children):
        tag = f"{decl.value}.{variant.value}"
        payload = variant.attrs["type"]
        if payload == VOID:
            lines.append(f"{tag} {{ return m00__ordinal > {index} }}")
            continue
        lines.append(f"{tag}(m00__left) {{ if m00__ordinal != {index} {{ return m00__ordinal > {index} }} "
                     f"match borrow m00__other {{ {tag}(m00__right) {{")
        if "named_fields" in variant.attrs:
            fields(decls[payload.name], tag, "m00__left", "m00__right")
        else:
            compare([("m00__left", "m00__right", f"Variant {tag}", variant.token)])
        lines.append("}")
        if len(decl.children) > 1: lines.append("_ { return false }")
        lines.append("} }")
    lines.append("}")
    return "\n".join(lines)


def _hash_body(decl, trait, decls, sites):
    """Fold one hash per active field. Borrowing avoids copying or moving enum payloads."""
    lines = ["mut m00__hash: u64 = 14695981039346656037"]

    def mix(word):
        lines.append(f"m00__hash = int.wrapping_mul(m00__hash ^ {word}, 1099511628211)")

    def part(value, label, token):
        sites[len(lines) + 2] = (label, token)
        mix(f"{trait}.hash({value})")

    def fields(record, owner, base):
        for field in record.children:
            part(f"{base}.{field.value}", f"Field {field.value} of {owner}", field.token)

    if decl.kind == "type":
        fields(decl, decl.value, "m00__self")
    else:
        lines.append("match borrow m00__self {")
        for index, variant in enumerate(decl.children):
            tag = f"{decl.value}.{variant.value}"
            payload = variant.attrs["type"]
            pattern = tag if payload == VOID else f"{tag}(m00__payload)"
            lines.append(pattern + " {")
            mix(index)
            if "named_fields" in variant.attrs:
                fields(decls[payload.name], tag, "m00__payload")
            elif payload != VOID:
                part("m00__payload", f"Variant {tag}", variant.token)
            lines.append("}")
        lines.append("}")
    lines.append("return m00__hash")
    return "\n".join(lines)


def _describe_body(decl, trait, decls, sites):
    """Emit checked writer calls in field order without staging an intermediate string."""
    lines = []
    module = trait.rsplit(".", 1)[0]

    def text(value):
        lines.append(f'try {module}.text(mut m00__out, "{value}")')

    def describe(value, label, token):
        sites[len(lines) + 2] = (label, token)
        lines.append(f"try {trait}.describe({value}, mut m00__out)")

    def fields(record, owner, base):
        text(owner + " {")
        for index, field in enumerate(record.children):
            text((", " if index else " ") + field.value + ": ")
            describe(f"{base}.{field.value}", f"Field {field.value} of {owner}", field.token)
        text(" }")

    if decl.kind == "type":
        fields(decl, decl.value, "m00__self")
    else:
        lines.append("match borrow m00__self {")
        for variant in decl.children:
            tag = f"{decl.value}.{variant.value}"
            payload = variant.attrs["type"]
            pattern = tag if payload == VOID else f"{tag}(m00__payload)"
            lines.append(pattern + " {")
            if "named_fields" in variant.attrs:
                fields(decls[payload.name], tag, "m00__payload")
            elif payload != VOID:
                text(tag + "(")
                describe("m00__payload", f"Variant {tag}", variant.token)
                text(")")
            else:
                text(tag)
            lines.append("}")
        lines.append("}")
    return "\n".join(lines)


def _rename_locals(method, nodes):
    """Give a generated method other names for the locals that the module declares or imports, which no local may
    have (E205). Its text has no call, so each name in it that is spelled like a local is that local."""
    declared = {n.value for n in nodes if n.kind != "import"}
    imports = [n.value for n in nodes if n.kind == "import"]
    bound = {p.value: p for p in method.attrs["params"]}
    pending, found = [method], []
    while pending:
        node = pending.pop()
        found.append(node)
        fields = list(node.attrs["pattern"].values()) if "pattern" in node.attrs else []
        bound.update({field.value: field for field in fields})
        if node.kind == "arm" and node.attrs.get("payload_name"): bound[node.attrs["payload_name"]] = node
        pending += [*node.children, *fields, *(c for key in ("params", "body", "else", "arms") for c in node.attrs.get(key, ()))]
    taken = {name for name in bound if name in declared or any(name in text for text in imports)}
    for node in found if taken else ():
        if node.value in taken and (node.kind in {"name", "param"} or node is bound.get(node.value)): node.value = f"m00__{node.value}"
        if node.kind == "arm" and node.attrs.get("payload_name") in taken: node.attrs["payload_name"] = f"m00__{node.attrs['payload_name']}"


def _from_fields(n, decls, equal_types, report, written=frozenset(), nodes=()):
    """Give an impl written from fields its generated methods; False after a diagnostic."""
    from crank_lang.frontend.frontend import Parser
    trait, head = n.value.rsplit(".", 1)[-1], n.attrs["self_type"]
    if trait not in DERIVABLE:
        report("E220", f"Only {', '.join(sorted(DERIVABLE))} can be implemented from fields", n.token); return False
    decl = decls.get(head.name)
    if n.attrs["generics"]:
        if decl is None or not decl.attrs.get("type_params") or (trait == "Describe" and decl.kind != "type"):
            kind = "record" if trait == "Describe" else "record or enum"
            report("E220", f"A generic {trait} impl from fields needs a generic {kind} declared in this module",
                   n.token); return False
    elif decl is None or head != Ty(head.name) or decl.attrs.get("type_params"):
        report("E220", f"impl {n.value} for {head} from fields needs a non-generic record or enum declared in this module",
               n.token); return False
    if decl.attrs.get("distinct"):
        report("E220", f"impl {n.value} for {head} from fields needs a record or enum; the distinct type {head} has no fields",
               n.token, _distinct_advice(trait, head.name, decl)); return False
    sites = {}
    if trait == "Describe":
        if "." not in n.value:
            report("E220", "Description from fields requires Describe from core:format", n.token)
            return False
        module = n.value.rsplit(".", 1)[0]
        signature = f"describe(m00__self: ref {head}, m00__out: mut {module}.Writer) -> {module}.Error!void"
        body = _describe_body(decl, n.value, decls, sites)
    elif trait == "Hash":
        signature = f"hash(m00__self: ref {head}) -> u64"
        body = _hash_body(decl, n.value, decls, sites)
    elif trait == "Ordered":
        signature = f"less(m00__self: ref {head}, m00__other: ref {head}) -> bool"
        body = _ordered_body(decl, n.value, decls, sites)
    elif n.attrs["generics"]:
        signature = f"equal(m00__self: ref {head}, m00__other: ref {head}) -> bool"
        body = _generic_equal_body(decl, head, n.value, decls, sites, equal_types, report)
        if body is None: return False
    else:
        signature = f"equal(self: ref {head}, other: ref {head}) -> bool"
        body = _equal_body(decl, head, decls, equal_types, report, written)
        if body is None: return False
    text = f"fn {signature} {{\n{body} }}"
    parser = Parser(text, internal=True)
    methods = parser.program().children
    if parser.diagnostics and "." in n.value:
        # Only this name comes from the source as it is: ref.Writer, for one, is no name of a type.
        # Module resolution, which knows whether the name is one of an import, refuses the impl.
        n.attrs["unspelled"] = True
        return True
    method = methods[0]
    _retarget(method, n.token, sites)
    # Only generated equality gets structural comparison privileges.
    if trait == "Equal" and not n.attrs["generics"]:
        method.attrs["from_fields"] = True
        _rename_locals(method, nodes)
    else: method.attrs["derived_trait"] = trait
    n.children = [method]
    return True


def _retarget(root, token, sites=None):
    """Point generated nodes at the impl, except calls mapped to a field or variant."""
    stack = [root]
    while stack:
        v = stack.pop()
        if isinstance(v, Node):
            if sites and v.kind == "call" and v.token.line in sites:
                v.attrs["derived_field"], v.token = sites[v.token.line]
            else:
                v.token = token
            stack.extend(v.children); stack.extend(v.attrs.values())
        elif isinstance(v, (list, tuple)): stack.extend(v)
        elif isinstance(v, dict): stack.extend(v.values())


def missing_method_notes(required, missing):
    return tuple((f"Required method {name} declared here", required[name].token) for name in missing)


def expand(nodes, diagnostics, attrs):
    """Check one module's traits and impls and replace them with functions.

    An impl of a trait this module does not declare is left pending in
    attrs: only module resolution knows which declaration the name imports.
    """
    def report(code, message, token, hint=""): diagnostics.append(Diagnostic(code, message, token, hint))
    traits, local_types = {}, set()
    for n in nodes:
        if n.kind in {"type", "enum", "context"}: local_types.add(n.value)
        if n.kind != "trait": continue
        seen = set()
        for m in n.children:
            if m.value in seen: report("E220", f"Trait {n.value} declares {m.value} twice", m.token)
            seen.add(m.value)
        if n.value in traits: report("E220", f"Duplicate trait {n.value}", n.token)
        if n.value in n.attrs["supers"]: report("E230", f"Trait {n.value} is its own supertrait", n.token)
        traits[n.value] = n
    out, implemented = [], set()
    decls = {n.value: n for n in nodes if n.kind in {"type", "enum"}}
    equal_types = {n.attrs["self_type"].name for n in nodes
                   if n.kind == "impl" and n.value.rsplit(".", 1)[-1] == "Equal"}
    written = {n.attrs["self_type"].name for n in nodes
               if n.kind == "impl" and n.value.rsplit(".", 1)[-1] == "Equal" and not n.attrs.get("from_fields")}
    for n in nodes:
        if n.kind == "trait":
            # One generic dispatcher per method types calls on a bounded
            # parameter; lowering replaces each call with the concrete impl.
            # A default method is the dispatcher with a body: a generic function
            # over Self, specialised for each type whose impl leaves it out.
            for m in n.children:
                bounds = m.attrs.get("bounds", {})
                if bounds:
                    generic = {p.value for p in m.attrs["params"] if p.attrs["comptime"] and p.attrs["type"] == Ty("Type")}
                    for name in bounds:
                        if name not in generic or name == "Self":
                            report("E220", f"Bound on {name}, which is not a compile-time type parameter of {m.value}", m.token)
                flags = {key: True for key in ("trait_default", "trait_associated", "mut_return") if m.attrs.get(key)}
                out.append(Node("fn", m.token, f"{n.value}__{m.value}", m.children, {
                    "params": [_type_parameter(m.token, "Self"), *m.attrs["params"]], "return": m.attrs["return"],
                    "using": m.attrs["using"], "constraints": [], "bounds": {**bounds, "Self": [n.value]},
                    "trait_dispatch": (n.value, m.value), "trait_types": n.attrs["types"], **flags}))
            # The trait itself: its supertraits, and a name for impls without methods.
            out.append(Node("fn", n.token, f"{n.value}__", [], {
                "params": [_type_parameter(n.token, "Self")], "return": VOID, "using": None, "constraints": [],
                "trait_dispatch": (n.value, ""), "trait_supers": list(n.attrs["supers"])}))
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
        if n.attrs.get("from_fields") and not _from_fields(n, decls, equal_types, report, written, nodes): continue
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
            if not pending:
                m = _marker(n, self_type)
                m.attrs["trait_pending"] = ""
                if n.attrs.get("unspelled"): m.attrs["derived_unspelled"] = True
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
        missing = [name for name in required if name not in provided and not required[name].attrs.get("trait_default")]
        if missing:
            diagnostics.append(Diagnostic("E222", f"Impl of {n.value} for {self_type} is missing {', '.join(missing)}",
                                          n.token, notes=missing_method_notes(required, missing)))
        associated = {}
        for name, m in provided.items():
            fixed = dict(associated)  # a failed comparison may leave half of its bindings behind
            if not conforms(_shape(m, self_type), _shape(required[name], self_type), trait.attrs["types"], associated):
                diagnostics.append(signature_mismatch(n.value, name, m, required[name], self_type,
                                                      trait.attrs["types"], fixed)); continue
            m.attrs["trait_impl"] = (n.value, name)
            _finish_method(m, n, self_type)
            out.append(m)
        if not provided:
            m = _marker(n, self_type)
            m.attrs["trait_impl"] = (n.value, "")
            out.append(m)
    if traits: attrs["traits"] = traits
    return out


def refuse_task_property_impls(checker):
    """E237 for an impl of task.Givable or task.Shareable outside the modules that ship with the
    compiler: the compiler derives both from the fields, and only a shipped module that wraps a
    C pointer may promise more (T-5 of docs/design/threads-and-task-io.md)."""
    from pathlib import Path
    from crank_lang.frontend.modules import in_bundled_folder
    for fns in checker.trait_methods.values():
        for fn in fns:
            property = task_property(checker, fn.attrs["trait_impl"][0])
            if property is None or (fn.token.file and in_bundled_folder(Path(fn.token.file).resolve())): continue
            checker.diagnostics.append(Diagnostic(
                "E238", f"task.{property} is derived by the compiler from the fields of {show(checker, impl_self_type(fn))}; "
                "a program does not implement it", fn.token,
                "Remove the impl. A type that holds a C pointer cannot cross into a task; copy the data into a Buffer."))


def _check_derived_equal(checker, derived, equal_impls):
    """Prove Equal for every application covered by the generated impl."""
    head = impl_self_type(derived)
    trait = derived.attrs["derived_trait"]
    message = f"Deriving {trait} for {show(checker, head)} requires an impl of Equal"
    if derived.attrs["trait_generic"]: message += " from base:equal"
    for equal in equal_impls.get(head.name, ()):
        args = match_impl(checker, equal, head)
        if args is None: continue
        # The two impls may rename or permute their parameters. Compare
        # bounds after unification, while both templates are still present.
        for name, arg in args.items():
            provided = implied(checker, derived.attrs.get("bounds", {}).get(arg.name, ()))
            for required in equal.attrs.get("bounds", {}).get(name, ()):
                if required not in provided:
                    checker.diagnostics.append(Diagnostic(
                        "E229", f"Derived {trait} for {show(checker, head)} does not satisfy "
                        f"the Equal bound {arg}: {source_name(required)}", derived.token,
                        f"Add {arg}: {source_name(required)} to the bounds of the {trait} impl."))
                    return
        return
    checker.diagnostics.append(Diagnostic("E229", message, derived.token, ""))


def refuse_derived_references(checker):
    """E237 for an impl from fields of a record that reaches a reference, which has no identity to
    compare, order, hash or describe (SPEC.md, "Reference fields"). The type may be from another module."""
    methods = {"Describe": "describe", "Equal": "equal", "Hash": "hash", "Ordered": "less"}
    for fn in checker.functions.values():
        trait = "Equal" if fn.attrs.get("from_fields") else fn.attrs.get("derived_trait")
        if trait is None: continue
        head = impl_self_type(fn)
        record = checker.data.templates.get(head.name) or checker.records.get(head.name)
        if record is None or record.kind != "type": continue
        # Check symbolic applications too. A nested record can already hold a
        # reference before the first concrete use of the derived method.
        field = next((f for f in record.children if checker.holds_reference(f.attrs["type"])), None)
        if field is None: continue
        ty = field.attrs["type"]
        what = "is a reference" if ty.name == "ref" else f"has type {show(checker, ty)}, which holds a reference"
        checker.diagnostics.append(Diagnostic(
            "E237", f"Field {field.value} of {show(checker, head)} {what}, so {trait} cannot be implemented from fields; "
            f"write {methods[trait]}() by hand and read what the reference refers to", field.token, ""))
        # The generated body and the need for Equal would only repeat this error.
        fn.attrs["instance_checked"] = True
        fn.attrs.pop("derived_trait", None)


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
                # Different method arguments can specialize one declaration
                # more than once for the same concrete Self.
                if fn.attrs.get("specialization_identity") and heads[head].token == fn.token: continue
                checker.diagnostics.append(Diagnostic("E226", f"Conflicting impls of {source_name(tag[0])} for {show(checker, impl_self_type(fn))}", fn.token, ""))
            heads[head] = fn
        tag = fn.attrs.get("trait_dispatch")
        if tag: dispatch[tag] = fn
    checker.trait_methods, checker.trait_dispatch = methods, dispatch
    checker.meant_traits = {name: trait for (trait, method), fn in dispatch.items()
                            if method == "" and (fn.attrs.get("trait_module"), name := source_name(trait)) in _MEANT}
    refuse_task_property_impls(checker)
    refuse_derived_references(checker)
    if "cleanup" in methods:
        # A Cleanup type owns even with no owning field, and every ownership question
        # the body checker asks (copy, replace, capture, element kind) needs to know.
        from crank_lang.semantics.ownership import cleanup_trait
        trait = cleanup_trait(checker, "Cleanup")
        for fn in methods["cleanup"]:
            record = checker.records.get(impl_self_type(fn).name)
            if trait is not None and fn.attrs["trait_impl"][0] == trait and record is not None:
                record.attrs.setdefault("drop", True)
    checker.trait_supers = supers = {trait: fn.attrs["trait_supers"] for (trait, name), fn in dispatch.items() if name == ""}
    for trait in supers:
        if trait in implied(checker, supers[trait]):
            checker.diagnostics.append(Diagnostic("E230", f"Trait {source_name(trait)} is its own supertrait", dispatch[trait, ""].token, ""))
    equal_impls = {}
    for fn in methods.get("equal", ()):
        if fn.attrs.get("base_equal"):
            equal_impls.setdefault(impl_self_type(fn).name, []).append(fn)
    checked = set()
    for fn in heads.values():
        trait, ty = fn.attrs["trait_impl"][0], impl_self_type(fn)
        # Check before specializing, while trait declarations are still present.
        if trait in supers:
            dispatcher = dispatch.get(fn.attrs["trait_impl"])
            if (fn.attrs.get("derived_trait") == "Describe"
                    and (not dispatcher or dispatcher.attrs.get("trait_module") != "core.format")):
                checker.diagnostics.append(Diagnostic(
                    "E220", "Description from fields requires Describe from core:format", fn.token, ""))
                continue
            if fn.attrs.get("from_fields") and not fn.attrs.get("base_equal"):
                checker.diagnostics.append(Diagnostic("E220", "Equality from fields requires Equal from base:equal", fn.token, ""))
                continue
            if (fn.attrs.get("derived_trait") == "Ordered" and fn.attrs["trait_generic"]
                    and (not dispatcher or dispatcher.attrs.get("trait_module") != "core.sort")):
                checker.diagnostics.append(Diagnostic(
                    "E220", "Generic ordering from fields requires Ordered from core:sort", fn.token, ""))
                continue
            if dispatcher and len(dispatcher.attrs.get("bounds", {})) > 1:
                _inherit_method_bounds(fn, dispatcher)
            if "method_bound_counts" in fn.attrs:
                _check_method_bounds(checker, fn)
        if (trait, ty.name) in checked: continue
        checked.add((trait, ty.name))
        # Markers and default-only impls have no receiver signature to
        # validate the type application. Check the resolved head itself,
        # before specialization removes the templates. Buffer uses elem.
        if trait in supers and (ty.args or ty.name in checker.data.templates):
            try:
                checker.data.application(ty, fn)
            except Fault as error:
                diagnostic = error.diagnostic
                checker.diagnostics.append(Diagnostic(diagnostic.code, source_name(diagnostic.message), fn.token, ""))
                continue
        # The supertrait check below only proves that a generic constructor
        # has an impl. A derivation must also imply that impl's bounds, even
        # when Hash itself inherits Equal. Avoid a second missing-impl error.
        if fn.attrs.get("derived_trait") in {"Hash", "Ordered"} and not fn.attrs.get("specialization_identity"):
            if (fn.attrs["trait_generic"] and ty.name in equal_impls
                    or meant_trait(checker, "Equal") not in supers.get(trait, ())):
                _check_derived_equal(checker, fn, equal_impls)
        for required in supers.get(trait, []):
            # A generic impl needs an impl of the supertrait for its constructor;
            # each use then proves the supertrait for its own type arguments.
            if fn.attrs["trait_generic"]:
                # Task properties have no user-written constructor impl.
                # Each use checks the fields of the actual instance below.
                held = task_property(checker, required) is not None or any(
                    other.attrs["trait_impl"][0] == required and impl_self_type(other).name == ty.name
                    for other in heads.values())
            else: held = implements(checker, required, ty)
            if not held:
                checker.diagnostics.append(Diagnostic(
                    "E229", f"Impl of {source_name(trait)} for {show(checker, ty)} requires an impl of its supertrait {source_name(required)}", fn.token, ""))
    return methods, dispatch


def _inherit_method_bounds(fn, dispatcher):
    """Check the impl body with the same method bounds its caller proves."""
    declared = dispatcher.attrs["params"][1:]
    actual = fn.attrs["params"][len(impl_parameters(fn)):]
    for param, target in zip(declared, actual):
        if not param.attrs["comptime"]: continue
        required = dispatcher.attrs["bounds"].get(param.value)
        if not required: continue
        # The prefix counted by method_bound_counts is written on the impl
        # method. Its obligations must follow from the inherited suffix.
        bounds = fn.attrs.setdefault("bounds", {}).setdefault(target.value, [])
        count = fn.attrs.get("method_bound_counts", {}).get(target.value, 0)
        for trait in required:
            if trait not in bounds[count:]: bounds.append(trait)


def _check_method_bounds(checker, fn):
    """The impl bounds must suffice for every method, even via defaults."""
    trait, method = fn.attrs["trait_impl"]
    for name, count in fn.attrs["method_bound_counts"].items():
        bounds = fn.attrs["bounds"][name]
        provided = implied(checker, bounds[count:])
        for bound in bounds[:count]:
            if bound in provided: continue
            if name not in impl_parameters(fn):
                checker.diagnostics.append(Diagnostic(
                    "E221", f"{method} requires {name}: {source_name(bound)} beyond the bounds declared by "
                    f"{source_name(trait)}.{method}", fn.token,
                    "Use only the bounds declared on the associated function."))
                continue
            checker.diagnostics.append(Diagnostic(
                "E221", f"{method} requires {name}: {source_name(bound)} beyond the bounds of the impl of "
                f"{source_name(trait)} for {show(checker, impl_self_type(fn))}", fn.token,
                "Put the bound on the impl so it holds for every method."))


def implied(checker, traits):
    """The given traits with every supertrait they imply."""
    out, todo = [], list(traits)
    while todo:
        trait = todo.pop(0)
        if trait in out: continue
        out.append(trait)
        todo.extend(checker.trait_supers.get(trait, []))
    return out


def _mentions_erased_type(ty, names):
    """Whether a signature type depends on the erased Self or its associated types."""
    if not isinstance(ty, Ty):
        return False
    return (ty.name.split(".", 1)[0] in names
            or _mentions_erased_type(ty.elem, names)
            or _mentions_erased_type(ty.size, names)
            or any(_mentions_erased_type(arg, names) for arg in ty.args))


def _object_safety_violations(checker, trait):
    """Return (declaring trait, method, reason) for an ineligible borrowed view.

    This is an analysis of resolved trait dispatch signatures, including all
    supertraits. The first parameter of each dispatcher is the compiler's own
    comptime Self, followed by the source parameters. Associated types used in
    a signature are unresolved in a view named by the trait alone.
    """
    reachable = set(implied(checker, [trait]))
    violations = []
    for (owner, method), fn in checker.trait_dispatch.items():
        if owner not in reachable or not method:
            continue
        params = fn.attrs["params"][1:]
        if fn.attrs.get("trait_associated"):
            reason = "associated function"
        elif any(param.attrs["comptime"] for param in params):
            reason = "comptime parameter"
        elif not (params[0].attrs.get("readonly") or params[0].attrs["mutable"]):
            reason = "receiver must be ref Self or mut Self"
        else:
            erased = {"Self", *fn.attrs.get("trait_types", ())}
            if not any(_mentions_erased_type(ty, erased) for ty in
                       [*(param.attrs["type"] for param in params[1:]), fn.attrs["return"]]):
                continue
            reason = "signature depends on Self or an associated type outside the receiver"
        violations.append((owner, method, reason))
    return violations


def _borrowed_view_methods(checker, trait, *, mutable):
    """Analyze the callable methods of a proposed view, without emitting dispatch.

    Return None for an ineligible trait, an empty tuple for a marker. Retain
    declaring identities so two parents with the same method name stay distinct.
    """
    if _object_safety_violations(checker, trait):
        return None
    owners = set(implied(checker, [trait]))
    return tuple((owner, method) for (owner, method), fn in checker.trait_dispatch.items()
                 if method and owner in owners and (mutable or fn.attrs["params"][1].attrs.get("readonly")))


def bound_traits(checker, name):
    """The bounds of a type parameter of the current function, supertraits included."""
    return implied(checker, checker.current.attrs.get("bounds", {}).get(name, []))


def _associated_positions(dispatcher):
    names = dispatcher.attrs.get("trait_types", ())
    if not names: return
    positions = [(None, dispatcher.attrs["return"])]
    positions.extend((i, p.attrs["type"]) for i, p in enumerate(dispatcher.attrs["params"][1:]))
    for index, ty in positions:
        pending = [(ty, ())]
        while pending:
            part, path = pending.pop()
            if part.elem is not None:
                pending.append((part.elem, path + (None,)))
            for i, arg in enumerate(part.args):
                pending.append((arg, path + (i,)))
            if part.name in names and not part.args and part.elem is None:
                yield part.name, index, path


def associated_types(checker, fn, *, concrete_self=False):
    """Map T.Item to its declaring trait, method and signature position.

    A parameter index counts from the first source parameter. None denotes
    the return type. Each path step selects an element (None) or a numbered
    type argument. All occurrences must agree by conforms().
    """
    out = {}
    for param, traits in fn.attrs.get("bounds", {}).items():
        if param == "Self":
            if not concrete_self: continue
            methods = ((fn.attrs["trait_dispatch"], fn),)
            if fn.attrs.get("trait_default"):
                # The body may use a type absent from its own signature.
                methods = [(tag, m) for tag, m in checker.trait_dispatch.items()
                           if tag[0] == fn.attrs["trait_dispatch"][0]]
        else:
            methods = checker.trait_dispatch.items()
        for trait in implied(checker, traits):
            for (owner, method), dispatcher in methods:
                if owner != trait: continue
                for name, index, path in _associated_positions(dispatcher):
                    key = name if param == "Self" else f"{param}.{name}"
                    out.setdefault(key, (param, trait, method, index, path))
    return out


def associated_binding(checker, ty, trait, method, index, path, token):
    """The impl type and substitutions for one associated type occurrence."""
    impl, bindings = impl_for(checker, (trait, method), ty, token)
    fn = checker.functions[impl]
    if fn.attrs.get("trait_default"):
        # An inherited default mentions the abstract name. Only a method
        # written by this impl can supply its concrete type.
        name = next(n for n, i, p in _associated_positions(fn) if (i, p) == (index, path))
        for (owner, other), dispatcher in checker.trait_dispatch.items():
            if owner != trait or other == method: continue
            for n, i, p in _associated_positions(dispatcher):
                if n != name: continue
                target, _ = impl_for(checker, (trait, other), ty, token)
                if not checker.functions[target].attrs.get("trait_default"):
                    return associated_binding(checker, ty, trait, other, i, p, token)
        raise Fault("E221", f"Impl of {source_name(trait)} for {show(checker, ty)} does not fix {name}", token)
    if index is not None:
        actual = fn.attrs["params"][len(bindings) + index].attrs["type"]
    else:
        actual = fn.attrs["return"]
        # MutableIterable.item returns mut Item: a reference to the item type.
        if fn.attrs.get("mut_result") and fn.attrs.get("mut_return"): actual = actual.elem
    for step in path:
        # A concrete generic record or enum has already been elaborated
        # to an instance name. Recover its arguments before indexing.
        actual = actual.elem if step is None else _application(checker, actual).args[step]
    return actual, bindings


def _symbolic_associated(checker, ty, trait, name):
    # Only the declaring trait's own default uses the bare name.
    current = checker.current.attrs
    if ty.name == "Self" and current.get("trait_default") and current["trait_dispatch"][0] == trait:
        return Ty(name)
    return Ty(f"{ty.name}.{name}")


def bind_associated(checker, fn, param, ty, mapping, site):
    """At a call, fix the callee's param.Item types from the type argument ty."""
    # A direct associated-function call names Self explicitly. Its signature
    # uses Item rather than the T.Item spelling of a bounded caller.
    if param == "Self" and ty.name in checker.generics:
        for name in fn.attrs.get("trait_types", ()):
            mapping[name] = _symbolic_associated(checker, ty, fn.attrs["trait_dispatch"][0], name)
        return
    concrete = param == "Self" and bool(fn.attrs.get("trait_types"))
    found = associated_types(checker, fn, concrete_self=concrete)
    for name, (owner, trait, method, index, path) in found.items():
        if owner != param: continue
        if ty.name in checker.generics:
            mapping[name] = _symbolic_associated(checker, ty, trait, name.split(".", 1)[1])
        else:
            actual, bindings = associated_binding(checker, ty, trait, method, index, path, site.token)
            mapping[name] = checker.substitute(actual, bindings)


TASK_PROPERTIES = ("Givable", "Shareable")


def task_property(checker, trait):
    """"Givable" or "Shareable" when trait is that property of base:task, found by the module
    that declares it and never by spelling alone; else None."""
    fn = getattr(checker, "trait_dispatch", {}).get((trait, ""))
    if fn is None or fn.attrs.get("trait_module") != "base.task": return None
    name = source_name(trait)
    return name if name in TASK_PROPERTIES else None


def task_property_holds(checker, property, ty):
    return task_property_breaker(checker, property, ty) is None


def task_property_breaker(checker, property, ty):
    """The compiler derives task.Givable and task.Shareable from the fields of a type
    (T-5 of docs/design/threads-and-task-io.md); an impl in a shipped module only adds to them.
    None when ty has the property, else the message that names the field that breaks it."""
    from crank_lang.semantics.task_loans import not_givable, spelled
    from crank_lang.semantics.task_loans import TaskTypes
    declared = {name: {impl_self_type(fn).name for fns in checker.trait_methods.values() for fn in fns
                       if task_property(checker, fn.attrs["trait_impl"][0]) == name} for name in TASK_PROPERTIES}
    records = {name: node for name, node in checker.records.items() if getattr(node, "kind", None) in {"type", "enum"}}
    types = TaskTypes(records, {}, givable=declared["Givable"])
    owner = types.holds(ty, TaskTypes.team_owner)
    if owner is not None: return f"{spelled(owner)} stays on the team caller"
    pointer = types.holds(ty, TaskTypes.pointer)
    if pointer is not None: return not_givable(types, ty, pointer)
    if property == "Givable": return None
    def position(types, held):
        record = types.records.get(held.name)
        return (record is not None and bool(record.attrs.get("capability")) and held.name not in declared["Shareable"]
                and any(field.attrs.get("private") for field in record.children))
    token = types.holds(ty, position)
    if token is None: return None
    if token == ty: return f"{spelled(ty)} is not task.Shareable: it has a position"
    path = types.field_path(ty, token)
    return (f"{spelled(ty)} is not task.Shareable: " + (f"field {'.'.join(path)} is " if path else "it holds ")
            + f"{spelled(token)}, which has a position")


def implements(checker, trait, ty):
    """True when ty has an impl of trait and of its supertraits whose own bounds hold for ty's arguments."""
    if ty.name in getattr(checker, "generics", ()):
        return trait in bound_traits(checker, ty.name)
    return all(_has_impl(checker, each, ty) for each in implied(checker, [trait]))


def _has_impl(checker, trait, ty):
    # Derived task properties can also occur transitively as supertraits.
    property = task_property(checker, trait)
    if property is not None: return task_property_holds(checker, property, ty)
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
    default = checker.trait_dispatch.get(tag)
    if default is not None and default.attrs.get("trait_default") and implements(checker, trait, ty):
        return default.value, {"Self": ty}
    raise Fault("E223", f"{show(checker, ty)} does not implement {source_name(trait)}", site)


def dispatch_call(checker, tag, mapping, site):
    """Keep method arguments when replacing the dispatcher's Self with impl arguments."""
    name, bindings = impl_for(checker, tag, mapping["Self"], site)
    if len(mapping) > 1:
        # Parameter names can differ between a declaration and its impl.
        declared = checker.trait_dispatch[tag].attrs["params"][1:]
        actual = checker.functions[name].attrs["params"][len(bindings):]
        for param, target in zip(declared, actual, strict=True):
            if param.attrs["comptime"]:
                bindings[target.value] = mapping[param.value]
    return name, bindings


def _candidate_bound(checker, trait, ty):
    """(impl, parameter, bound, argument) for the impl of trait whose head matches ty but whose own bound fails."""
    for fns in checker.trait_methods.values():
        for fn in fns:
            if fn.attrs["trait_impl"][0] != trait: continue
            found = match_impl(checker, fn, ty)
            if found is None: continue
            for name, bounds in fn.attrs.get("bounds", {}).items():
                for bound in bounds if name in found else ():
                    if not implements(checker, bound, found[name]): return fn, name, bound, found[name]
            return None
    return None


def _requirer(checker, fn):
    """The function whose bound a call has to prove, as the source names it."""
    if fn.attrs.get("trait_dispatch"):
        trait, method = fn.attrs["trait_dispatch"]
        return f"{source_name(trait)}.{method}" if method else source_name(trait)
    if fn.attrs.get("trait_impl"):
        trait, method = fn.attrs["trait_impl"]
        return f"{source_name(trait)}.{method} for {show(checker, impl_self_type(fn))}"
    return source_name(fn.value)


def unmet_bound(checker, trait, ty, lead=""):
    """(hint, notes) for E223: which trait, supertrait or bound of a candidate impl the type ty misses.

    source_name() drops module prefixes, so two traits of one name read alike in the
    message. The notes point at the declarations that were actually compared."""
    parts, notes = [lead] if lead else [], []
    def declared(each):
        dispatcher = checker.trait_dispatch.get((each, ""))
        if dispatcher is not None and dispatcher.token is not None:
            notes.append((f"Trait {source_name(each)} declared here", dispatcher.token))
    if ty.name in getattr(checker, "generics", ()):
        declared(trait)
        parts.append(f"{ty.name} is a type parameter without the bound {ty.name}: {source_name(trait)}")
        return ". ".join(parts) + ".", tuple(notes)
    missing = next((each for each in implied(checker, [trait]) if not _has_impl(checker, each, ty)), trait)
    if missing != trait:
        parts.append(f"{show(checker, ty)} must also implement {source_name(missing)}, a supertrait of {source_name(trait)}")
    declared(missing)
    candidate = None if task_property(checker, missing) else _candidate_bound(checker, missing, ty)
    if candidate is not None:
        fn, name, bound, argument = candidate
        parts.append(f"The impl of {source_name(missing)} for {source_name(impl_self_type(fn))} requires "
                     f"{name}: {source_name(bound)}, and {show(checker, argument)} does not implement {source_name(bound)}")
        notes.append((f"Candidate impl of {source_name(missing)} declared here", fn.token))
    return (". ".join(parts) + "." if parts else ""), tuple(notes)


def check_bound(checker, fn, param, ty, site):
    """A call proves every bound of the callee for its type argument."""
    for trait in fn.attrs.get("bounds", {}).get(param.value, []):
        if not implements(checker, trait, ty):
            property = task_property(checker, trait)
            if property: checker.fail("E223", task_property_breaker(checker, property, ty), site)
            hint, notes = unmet_bound(checker, trait, ty,
                                      f"{_requirer(checker, fn)} requires {param.value}: {source_name(trait)}")
            raise Fault("E223", f"{show(checker, ty)} does not implement {source_name(trait)}", site.token, hint, notes=notes)


def _type_node(ty, token, site):
    """Spell a type as the call-shaped operand a compile-time parameter takes."""
    if ty == Ty(ty.name): return Node("name", token, ty.name)
    if ty.name in {"buffer", "slice"} and ty.size is None:
        name = "Buffer" if ty.name == "buffer" else "[]"
        return Node("call", token, children=[Node("name", token, name), _type_node(ty.elem, token, site)])
    if ty.args and ty.elem is None and ty.size is None:
        return Node("call", token, children=[Node("name", token, ty.name), *(_type_node(a, token, site) for a in ty.args)])
    raise Fault("E220", f"{source_name(ty)} cannot be the type argument of a generic impl yet", site.token)


def receiver_hint(n, fn):
    """Spell the leading argument of an invalid method call from its declaration."""
    if fn is None or fn.attrs.get("trait_associated") or fn.attrs.get("trait_module") == "base.cleanup":
        return ""
    target, _ = n.attrs["receiver_hint"]
    owner = n.children[0].children[0]
    params = [p for p in fn.attrs["params"] if not p.attrs["comptime"]]
    if len(params) != len(n.children) or owner.token.kind != "id":
        return ""
    # A ref parameter borrows a plain argument. Only mut is explicit here.
    mode = "mut " if params[0].attrs["mutable"] else ""
    rest = ", ..." if len(params) > 1 else ""
    return f"Write {target}({mode}{owner.token.text}{rest})."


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
        hint = ""
        if len(dispatch) == 1 and "receiver_hint" in n.attrs:
            hint = receiver_hint(n, dispatch.get(n.attrs["receiver_hint"][1]))
        checker.fail("E228", f"A trait method is called through its trait: {named}", n,
                     hint or "value.method() is not a trait call form.")
    dispatcher = dispatch[owner.value]
    if dispatcher.attrs.get("trait_module") == "base.cleanup" and method == "cleanup":
        checker.fail("E333", "Cleanup.cleanup is called by the compiler only; end the value by its last use or move it into a consuming function", n)
    if dispatcher.attrs.get("trait_associated"):
        # The type is the first operand; the generic call proves the bound and
        # lowering picks the impl.
        if not operands:
            checker.fail("E231", f"An associated function names its type: {source_name(owner.value)}.{method}(Type)", n)
        n.children = [Node("name", callee.token, dispatcher.value), *operands]
        return
    if not operands: checker.fail("E220", f"Trait method {method} needs a receiver", n)
    receiver = operands[0]
    value = receiver.children[0] if receiver.kind == "prefix" and receiver.value == "mut" else receiver
    # Only its type matters here: the direct call checks how the parameter takes it.
    if checker.dyn_views and value.kind in {"name", "member"}:
        from crank_lang.frontend.dyn_views import receiver_call
        if receiver_call(checker, n, value, (owner.value, method)): return
    actual = checker.expr(value, projection_base=True)
    # A ref T value calls the methods of T, as it passes to a ref T parameter.
    if actual.name == "ref" and value is receiver: actual = actual.elem
    # Resolve bounds as well as heads here so a missing impl on a generic
    # field argument is reported on the field, before specializing less().
    if "derived_field" in n.attrs and not implements(checker, owner.value, actual):
        checker.fail("E223", f"{n.attrs['derived_field']} has type {show(checker, actual)}, "
                     f"which does not implement {source_name(owner.value)}", n)
    if actual.name in checker.generics:
        if checker.current.attrs.get("bounds", {}).get(actual.name) is None: return
        found = [trait for trait in bound_traits(checker, actual.name) if trait in dispatch]
        if not found:
            held = ", ".join(map(source_name, bound_traits(checker, actual.name))) or "none"
            wanted = " or ".join(f"{actual.name}: {source_name(trait)}" for trait in sorted(dispatch))
            checker.fail("E225", f"{method} is not provided by the bounds of {actual.name}", n,
                         f"{method} is declared by {' or '.join(sorted(map(source_name, dispatch)))}; "
                         f"the bounds of {actual.name} give {held}. Add {wanted} to the where clause.")
        n.children = [Node("name", callee.token, dispatch[found[0]].value),
                      Node("name", callee.token, actual.name), *operands]
        return
    matches = [(fn, found) for fn in checker.trait_methods.get(method, []) if fn.attrs["trait_impl"][0] in dispatch
               for found in [match_impl(checker, fn, actual)] if found is not None]
    if not matches:
        if dispatcher.attrs.get("trait_default") and implements(checker, owner.value, actual):
            n.children = [Node("name", callee.token, dispatcher.value),
                          _type_node(_application(checker, actual), callee.token, n), *operands]
            return
        hint, notes = unmet_bound(checker, owner.value, actual, f"{source_name(owner.value)}.{method} is called on "
                                  f"{show(checker, actual)}") if len(dispatch) == 1 else ("", ())
        raise Fault("E223", f"{show(checker, actual)} does not implement {' or '.join(sorted(map(source_name, dispatch)))}",
                    n.token, hint, notes=notes)
    fn, found = matches[0]
    # Direct calls bypass the dispatcher's Self bound. The impl function
    # checks its own bounds, but a supertrait can constrain the same
    # constructor more tightly than the selected impl.
    if fn.attrs["trait_generic"]:
        for required in checker.trait_supers.get(owner.value, ()):
            if not implements(checker, required, actual):
                label = show(checker, actual)
                parent = source_name(required)
                hint, notes = unmet_bound(checker, required, actual,
                    f"{source_name(owner.value)}.{method} requires {label} to implement its supertrait {parent}")
                raise Fault("E223", f"{label} does not implement {parent}", n.token, hint, notes=notes)
    # A generic impl is an ordinary generic function: pass its type arguments explicitly.
    types = [_type_node(found[name], callee.token, n) for name in impl_parameters(fn)]
    n.children = [Node("name", callee.token, fn.value), *types, *operands]


ITER_METHODS = ("start", "has_item", "item", "advance")
# The traits that a loop and == mean, by the module that declares them and never by spelling alone.
_MEANT = {("base.iter", "Iterable"), ("base.iter", "MutableIterable"), ("base.equal", "Equal")}


def meant_trait(checker, name):
    """The trait of base that a loop or == means; None where no module of the program loads it.

    The implementations of Equal carry base_equal as well, for the time after the traits are gone."""
    return getattr(checker, "meant_traits", {}).get(name)


def own_trait_hint(checker, name, module, ty, site, use):
    """The help where the file of site has the type implement a trait of its own with the name of one that the language uses."""
    for fns in getattr(checker, "trait_methods", {}).values():
        for fn in fns:
            trait = fn.attrs["trait_impl"][0]
            # Other files stay out: a check of single modules does not see all of them.
            if (fn.token.file == site.token.file and source_name(trait) == name and trait != meant_trait(checker, name)
                    and match_impl(checker, fn, ty) is not None):
                return f"{source_name(ty.name)} implements a trait of the program named {name}. {use} the one of {module}."
    return ""


def lower_for(checker, n, ty):
    """Rewrite for item in PLACE over an Iterable type into the hand-written cursor loop.

        let mut cursor = Iterable.start(PLACE)
        while Iterable.has_item(PLACE, cursor) {
            let item = Iterable.item(PLACE, cursor)
            cursor = Iterable.advance(PLACE, cursor)
            BODY
        }

    The calls resolve to the impl's functions like any other trait call, so no
    backend sees an iterator. Advancing before BODY keeps continue correct.
    """
    source, token = n.children[0], n.token
    wanted = "MutableIterable" if n.attrs["mutable"] else "Iterable"
    trait = meant_trait(checker, wanted)
    if n.attrs["mutable"] and ty.name in checker.generics:
        # Only a for mut whose root is a parameter of type C marks its function
        # for per-instance checking (mark_instance_checked); any other root
        # reaches here in the once-checked generic body.
        checker.fail("E391", f"for mut over the type parameter {ty.name} walks a parameter of that type", n,
                     f"Take the collection as a parameter c: mut {ty.name} and loop over c.")
    if trait is None or not implements(checker, trait, ty):
        # The same answer whether or not another module loads base:iter.
        if ty.name not in checker.records and ty.name not in checker.generics:
            checker.fail("E103", f"for requires an array, slice, buffer or a type that implements {wanted}, not {show(checker, ty)}", n)
        checker.fail("E223", f"{show(checker, ty)} does not implement {wanted}", n, own_trait_hint(checker, wanted, "base:iter", ty, n, "A loop uses"))
    root = checker.root(source)
    if root is None or source.kind == "prefix":
        checker.fail("E390", "for over an Iterable type iterates a named place, which is read at every step", n,
                     "Bind the collection with let first.")
    cursor = f"{n.value}__cursor_{token.line}_{token.col}"

    def call(method, *operands):
        return Node("call", token, children=[Node("member", token, method, [Node("name", token, trait)]),
                                             copy.deepcopy(source), *operands],
                    attrs={"trait_scope": (trait,)})
    def name(): return Node("name", token, cursor)
    start = Node("bind", token, cursor, [call("start")], {"mutable": True, "type": None})
    item = Node("bind", token, n.value, [call("item", name())], {"mutable": False, "type": None})
    step = Node("assign", token, "=", [name(), call("advance", name())])
    if n.attrs["mutable"]:
        # The item is an exclusive alias of PLACE for the rest of the body, so
        # advance first: let next = advance(PLACE, c); let x = mut item(mut PLACE, c); c = next.
        # The alias itself makes any other use of PLACE in the body E172.
        borrowed = Node("prefix", token, "mut", [copy.deepcopy(source)])
        alias = Node("call", token, children=[Node("member", token, "item", [Node("name", token, trait)]),
                                               borrowed, name()], attrs={"trait_scope": (trait,)})
        item = Node("bind", token, n.value, [Node("prefix", token, "mut", [alias])], {"mutable": False, "type": None})
        # let x = mut item(mut PLACE, c); c = advance(PLACE, c). advance runs
        # before the body writes through x, so origins lets it read PLACE.
        advance = call("advance", name())
        advance.attrs["iteration_advance"] = True
        step = Node("assign", token, "=", [name(), advance])
    # The cursor is declared in the enclosing block, which inserts cursor_bind before the loop.
    loop = Node("while", token, children=[call("has_item", name())],
                attrs={"body": [item, step, *n.attrs["body"]], **({} if n.attrs["mutable"] else {"iteration_root": root})})
    checker.stmt(start)
    n.kind, n.value, n.children, n.attrs = "while", None, loop.children, {**loop.attrs, "cursor_bind": start,
                                                     **({"label": n.attrs["label"]} if "label" in n.attrs else {})}
    checker.stmt(n)


def _walks_parameter_mutably(body, places):
    """True when a for mut in body walks a parameter whose type is a type parameter."""
    pending = list(body)
    while pending:
        node = pending.pop()
        if node.kind == "for" and node.attrs.get("mutable"):
            root = node.children[0]
            while root.kind in {"member", "index"}: root = root.children[0]
            if root.kind == "name" and root.value in places: return True
        pending.extend(node.children)
        for value in node.attrs.values():
            if isinstance(value, list): pending.extend(v for v in value if isinstance(v, Node))
    return False


def mark_instance_checked(checker):
    """Mark generic functions whose body has a for mut: each is checked per instance.

    for mut x in c binds x to MutableIterable.item's place over c. That place is only
    known once the impl for C is, so such a body is copied with its type
    arguments substituted at every concrete call and checked as that copy.
    """
    changed = False
    for fn in checker.functions.values():
        if fn.attrs.get("instance_checked"):
            changed = True
            continue
        params = fn.attrs.get("params", [])
        types = {p.value for p in params if p.attrs["comptime"] and p.attrs["type"] == Ty("Type")}
        places = {p.value for p in params if not p.attrs["comptime"] and p.attrs["type"].name in types}
        if fn.children and places and _walks_parameter_mutably(fn.children, places):
            fn.attrs["instance_checked"] = changed = True
    # A generic that passes its own type parameter to one is copied per instance too,
    # so every call of a marked function finally names a concrete type. Without a
    # marked callee the forwarding scans cannot find a new instance.
    while changed:
        changed = False
        for fn in checker.functions.values():
            if fn.attrs.get("instance_checked") or not fn.children: continue
            types = {p.value for p in fn.attrs.get("params", []) if p.attrs["comptime"] and p.attrs["type"] == Ty("Type")}
            if types and _forwards_type_parameter(checker, fn.children, types):
                fn.attrs["instance_checked"] = changed = True


def _forwards_type_parameter(checker, body, types):
    pending = list(body)
    while pending:
        node = pending.pop()
        if node.kind == "call" and node.children and node.children[0].kind == "name":
            callee = checker.functions.get(node.children[0].value)
            if callee is not None and callee.attrs.get("instance_checked"):
                operands = list(node.children[1:])
                while operands:
                    operand = operands.pop()
                    if operand.kind == "name" and operand.value in types: return True
                    operands.extend(operand.children)
        pending.extend(node.children)
        for value in node.attrs.values():
            if isinstance(value, list): pending.extend(v for v in value if isinstance(v, Node))
    return False


def _mentions(ty, names):
    if ty is None: return False
    return (ty.name in names or ty.name.split(".", 1)[0] in names or _mentions(ty.elem, names)
            or any(_mentions(arg, names) for arg in ty.args))


def _substitute_types(checker, node, mapping, parameters):
    pending = [node]
    while pending:
        n = pending.pop()
        if n.kind == "name" and n.value in parameters:
            spelled = _type_node(mapping[n.value], n.token, n)
            n.kind, n.value, n.children = spelled.kind, spelled.value, spelled.children
        for key, value in n.attrs.items():
            if isinstance(value, Ty): n.attrs[key] = checker.substitute(value, mapping)
            elif isinstance(value, list): pending.extend(v for v in value if isinstance(v, Node))
            elif isinstance(value, dict): pending.extend(v for v in value.values() if isinstance(v, Node))
        pending.extend(n.children)


def instance_call(checker, n, fn, args):
    """Route a call of an instance-checked generic to its concrete copy.

    Returns the copy's name, declaration and runtime arguments; the copy is
    appended to the program, so the check loop checks it after this caller.
    """
    from crank_lang.frontend.frontend import type_operand
    from crank_lang.frontend.generic_data import CONTENT_NAMES, _instance_number
    params = fn.attrs["params"]
    if len(params) != len(args):
        if len(args) == sum(not p.attrs["comptime"] for p in params):
            checker.fail("E360", f"{checker.function_display(fn.value)} walks a comptime type with for mut, so its comptime arguments are not inferred", n,
                         "Write the comptime arguments.")
        checker.argument_count_error(fn, args, n)
    mapping = {}
    for param, arg in zip(params, args):
        if not param.attrs["comptime"]: continue
        if param.attrs["type"] != Ty("Type"):
            checker.fail("E391", f"{fn.value} has a for mut, so it takes only Type compile-time parameters yet", arg)
        ty = checker.resolve_data_type(type_operand(arg), arg)
        checker.valid_type(ty, arg)
        if _mentions(ty, checker.generics):
            checker.fail("E391", f"{fn.value} walks {param.value} with for mut, so it needs a concrete type, not {show(checker, ty)}", arg,
                         "Call it from a function over the concrete collection type.")
        mapping[param.value] = ty
        check_bound(checker, fn, param, ty, arg)
        bind_associated(checker, fn, param.value, ty, mapping, arg)
    parameters = {p.value for p in params if p.attrs["comptime"]}
    key = (fn.value, tuple((name, mapping[name]) for name in sorted(parameters)))
    instances = checker.__dict__.setdefault("for_mut_instances", {})
    if key not in instances:
        instance = copy.deepcopy(fn)
        # Kept modules are joined without rewriting calls in their bodies.
        number = _instance_number(key) if CONTENT_NAMES[0] else len(instances)
        name = f"{fn.value}__for_mut_{number}"
        while name in checker.functions: name += "_"
        instance.value = name
        checker.made_names[name] = f"{fn.value} of {key[1]}"
        for attr in ("instance_checked", "bounds"): instance.attrs.pop(attr, None)
        forget_declaration(instance)
        instance.attrs["params"] = [p for p in instance.attrs["params"] if not p.attrs["comptime"]]
        _substitute_types(checker, instance, mapping, parameters)
        checker.functions[name] = instance
        checker.program.children.append(instance)
        instances[key] = name
        checker.chains.record_checked(checker, name, fn.value, tuple(mapping[p.value] for p in params if p.attrs["comptime"]), n.token)
    name = instances[key]
    runtime = [arg for param, arg in zip(params, args) if not param.attrs["comptime"]]
    n.children = [Node("name", n.children[0].token, name), *runtime]
    n.attrs["callee"] = name
    return name, checker.functions[name], runtime
