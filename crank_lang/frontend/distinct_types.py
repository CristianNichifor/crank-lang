"""Distinct types: nominal wrappers erased before IR (docs/design/distinct-types-design.md).

`distinct type Name = Base` parses to a record with one hidden field, so the
checker gives Name its own identity and the record privacy rules for free.
Name.wrap, Name.unwrap and Name.base are checked here. After checking,
erase() replaces Name by Base in every type and each operation by its
operand, so no backend sees a distinct type and a program without one
pays nothing.
"""
import re

from crank_lang.frontend.frontend import Diagnostic, Fault, Node, Ty, borrowed_type, STRING

# The hidden field. "$" is not an identifier character, so source code can
# neither read the field nor build the record with a literal.
BASE_FIELD = "$base"
OPERATIONS = ("wrap", "unwrap", "base")
_LISTABLE = frozenset(OPERATIONS)


def generic_examples(name):
    """The two supported declarations that stand in for a generic distinct type called name."""
    return f"distinct type {name}U64 = u64", f"type {name}(comptime T: Type) {{ value: T }}"


def generic_hint(name):
    per_base, record = generic_examples(name)
    return (f"Declare one distinct type per base. For example: {per_base}. "
            f"For one name over every base, declare a generic record, which is also a type of its own: {record}")


def parse_declaration(parser, t):
    """distinct type Name = Base [{ wrap, unwrap, base }]"""
    parser.take()  # type
    name = parser.ident()
    if parser.t.text == "(":
        raise Fault("E402", "Generic distinct types are not supported yet", parser.t, generic_hint(name.text))
    parser.expect("=")
    base = parser.typ()
    attrs = {"distinct": True}
    if parser.accept("{"):
        listed = []
        while parser.t.text != "}" and parser.t.kind != "eof":
            operation = parser.ident()
            if operation.text not in _LISTABLE:
                raise Fault("E403", f"{operation.text} is not an exportable operation of a distinct type", operation,
                            "List wrap, unwrap or base; base_mut never leaves its module.")
            if operation.text in listed:
                raise Fault("E403", f"{operation.text} is listed twice", operation)
            listed.append(operation.text)
            if not parser.accept(","): break
        parser.expect("}")
        attrs["distinct_exports"] = tuple(listed)
        attrs["distinct_list_token"] = name
    parser.accept(";")
    parser.distinct_seen = True
    field = Node("field", name, BASE_FIELD, attrs={"type": base, "mutable": False, "private": True})
    return Node("type", t, name.text, [field], attrs)


def check_operation_lists(nodes, diagnostics):
    """An operation list exports operations, so it needs an exported type (E403)."""
    for node in nodes:
        if node.kind == "type" and "distinct_exports" in node.attrs and not node.attrs.get("export"):
            diagnostics.append(Diagnostic(
                "E403", f"{node.value} lists exported operations but is not exported",
                node.attrs["distinct_list_token"], "Write pub distinct type, or drop the list."))


def base_type(declaration):
    return declaration.children[0].attrs["type"]


def index(checker):
    """Collect the distinct declarations and check their bases (E402, E709)."""
    checker.distinct = {name: n for name, n in checker.records.items() if n.attrs.get("distinct")}
    for name, declaration in checker.distinct.items():
        try:
            seen, ty = [name], base_type(declaration)
            while ty.name in checker.distinct and not ty.args and ty.elem is None:
                if ty.name in seen:
                    checker.fail("E709", f"Distinct type {checker.display(declaration)} refers to itself", declaration)
                seen.append(ty.name)
                ty = base_type(checker.distinct[ty.name])
            check_base(checker, declaration, base_type(declaration))
        except Fault as error:
            checker.diagnostics.append(error.diagnostic)


def check_base(checker, declaration, base):
    """A view, str, error union, borrow, context or token has no second name (E402)."""
    reason = None
    if base.name in {"slice", "str"} or base == STRING: reason = "a view"
    elif base.name == "error": reason = "an error union"
    elif borrowed_type(base): reason = "a borrow"
    elif base.name == "fn": reason = "a function"
    elif base.name in {"void", "Type"}: reason = "not a runtime value type"
    elif base.name in checker.contexts: reason = "a context"
    elif checker.capability_type(base) or base.size in {"task.Cancel", "task.Executor", "time.Clock", "time.Instant", "time.Duration"}: reason = "a capability token"
    if reason is not None:
        checker.fail("E402", f"The base of distinct type {checker.display(declaration)} is {reason}", declaration,
                     "Views carry origins and tokens carry authority; neither gets a second name.")


def is_distinct(checker, ty):
    return isinstance(ty, Ty) and ty.name in checker.distinct


def mentions(checker, ty):
    """True if ty is or contains a distinct type.

    The fields of a record are looked at once: Pair(Pair(Pair(T))) names each level
    twice, so a walk of every path would double with each level.
    """
    pending, entered = [ty], set()
    while pending:
        t = pending.pop()
        if not isinstance(t, Ty): continue
        if t.name in checker.distinct: return True
        if t.elem is not None: pending.append(t.elem)
        pending.extend(t.args)
        if t.name in entered: continue
        declaration = checker.records.get(t.name)
        if declaration is not None and declaration.attrs.get("display_name"):
            entered.add(t.name)
            pending.extend(f.attrs["type"] for f in declaration.children)
    return False


def conversion_hint(checker, want, got):
    """E400 for a mismatch at a typed boundary that involves a distinct type."""
    def strip(t):
        while isinstance(t, Ty) and t.name in {"error", "ref"} and t.elem is not None: t = t.elem
        return t
    want, got = strip(want), strip(got)
    if is_distinct(checker, want):
        return f"Write {checker.display(checker.distinct[want.name])}.wrap(value) where the module allows it."
    if is_distinct(checker, got):
        return f"Write {checker.display(checker.distinct[got.name])}.unwrap(value) where the module allows it."
    return None


def check_generic_numbers(checker):
    """Refuse a generic function that calculates with a type parameter for a distinct type (E404).

    The concrete copies are checked after erase, where the type is its base, so this follows the
    calls of the program with the distinct types still in place, as lowering will make the copies.
    """
    from crank_lang.frontend.traits import dispatch_call
    calls = checker.generic_calls
    pending = [call for name in calls if name not in checker.functions or not any(
        p.attrs["comptime"] for p in checker.functions[name].attrs["params"]) for call in calls[name]]
    seen = set()
    while pending:
        name, mapping, site = pending.pop()
        if not any(isinstance(ty, Ty) and mentions(checker, ty) for ty in mapping.values()): continue
        callee = checker.functions.get(name)
        dispatch = callee.attrs.get("trait_dispatch") if callee is not None else None
        if dispatch: name, mapping = dispatch_call(checker, dispatch, mapping, site)
        key = (name, tuple(sorted((parameter, str(value)) for parameter, value in mapping.items())))
        if key in seen: continue
        seen.add(key)
        for parameter, (node, operator) in checker.generic_numbers.get(name, {}).items():
            ty = mapping.get(parameter)
            if ty is not None and is_distinct(checker, ty):
                checker.fail("E404", f"{checker.function_display(name)} applies {operator} to distinct type "
                                     f"{checker.type_name(ty)} (line {node.token.line})", site,
                             "Unwrap the value in its declaring module, or give the type a function for it.")
        pending.extend((inner, {p: checker.substitute(value, mapping) if isinstance(value, Ty) else value
                                for p, value in given.items()}, site) for inner, given, _ in calls.get(name, ()))


def operation(checker, n):
    """The (declaration, name) of a Name.op(...) call on a distinct type, else None."""
    callee = n.children[0]
    if callee.kind != "member" or callee.children[0].kind != "name": return None
    owner = callee.children[0].value
    declaration = checker.distinct.get(owner)
    if declaration is None or any(owner in scope for scope in checker.scopes): return None
    return declaration, callee.value


def check_operation(checker, n, declaration, name):
    shown = checker.display(declaration)
    if name not in OPERATIONS:
        checker.fail("E108", f"{shown} has no operation {name}", n, "The operations are wrap, unwrap and base.")
    exported = declaration.attrs.get("distinct_exports", ())
    allowed = name in exported or (name == "base" and "unwrap" in exported)
    if not allowed and not checker.same_module(declaration):
        listed = "{ " + ", ".join(exported) + " }" if exported else "no operations"
        checker.fail("E401", f"{shown}.{name} is private to the module that declares {shown}", n,
                     f"Its declaration exports {listed}; call that module's functions instead.")
    args = n.children[1:]
    if len(args) != 1: checker.fail("E108", f"{shown}.{name} takes one argument", n)
    argument = args[0]
    own, base = Ty(declaration.value), base_type(declaration)
    if name == "wrap":
        checker.expect_type(base, checker.expr(argument), argument)
        result = own
    elif name == "unwrap":
        checker.expect_type(own, checker.value_expr(argument), argument)
        result = base
    else:
        if argument.kind != "prefix" or argument.value != "ref":
            checker.fail("E108", f"{shown}.base borrows its operand: write {shown}.base(ref x)", argument)
        checker.expect_type(Ty("ref", own), checker.expr(argument), argument)
        result = Ty("ref", base)
    n.attrs["distinct_operation"] = name
    return result


def erase(checker):
    """Replace every distinct type by its base and every operation by its operand.

    Box(Name) and Box(Base) stay two instances of generic data, each printed under
    the name it was written with. Lowering finds out whether a copy of a generic
    function needs them to be one, and then asks for unify_instances.
    """
    bases = {name: base_type(n) for name, n in checker.distinct.items()}
    applications = getattr(getattr(checker, "data", None), "applications", {})
    if _any_named(applications, bases): checker.data.may_unify = True
    _replace(checker, bases)
    checker.distinct = {}


def _replace(checker, bases, names=None):
    """Rewrite every type of the program named in bases to the type it stands for.

    names does the same for the names of functions and instances that nodes hold as text.

    Equal types become one object, the first the walk meets, so a program holds
    few types and most references repeat an object already answered. by_identity
    answers those without hashing the type's structure again. Its entries keep
    their key alive: a replaced type may lose its last reference during the walk,
    and its id could then name another type. Both tables end with this call.
    """
    data = getattr(checker, "data", None)
    types = {}
    by_identity = {}

    def erase_type(ty):
        known = by_identity.get(id(ty))
        if known is not None: return known[1]
        result = types.get(ty)
        if result is None:
            if ty.elem is None and not ty.args:
                result = erase_type(bases[ty.name]) if ty.name in bases else ty
            else:
                elem = erase_type(ty.elem) if ty.elem is not None else None
                args = tuple(erase_type(a) for a in ty.args)
                result = ty if elem is ty.elem and args == ty.args else Ty(ty.name, elem, ty.size, args)
            types[ty] = result
        by_identity[id(ty)] = ty, result
        return result

    seen = {}

    def walk_node(value):
        key = id(value)
        known = seen.get(key)
        if known is not None: return known
        attrs = value.attrs
        if attrs.get("distinct_operation"):
            operand = value.children[1]
            literal = operand.children[0] if operand.kind == "prefix" and operand.value == "-" else operand
            if literal.kind == "literal" and "resolved" in literal.attrs:
                # The re-check before IR has no distinct context left to type it.
                literal.attrs["constant_type"] = erase_type(literal.attrs["resolved"])
            seen[key] = result = walk(operand)
            return result
        seen[key] = value
        if value.kind == "name" and value.value in bases:
            # A type operand such as buffer(UserId, n) names its base.
            erased = erase_type(Ty(value.value))
            if erased.elem is None and not erased.args and erased.size is None: value.value = erased.name
        if names:
            if value.kind in _NAME_KINDS and value.value in names: value.value = names[value.value]
            for k in _NAME_ATTRIBUTES:
                if attrs.get(k) in names: attrs[k] = names[attrs[k]]
        children = value.children
        if type(children) is list:
            # In place, without a frame per list: most nodes have few children or none.
            for i, item in enumerate(children):
                kind = type(item)
                if kind is Node: children[i] = walk_node(item)
                elif kind in _CONTAINERS: children[i] = walk(item)
        else:
            value.children = walk(children)
        for k, v in attrs.items():
            kind = type(v)
            if kind is Ty:
                known = by_identity.get(id(v))
                attrs[k] = known[1] if known is not None else erase_type(v)
            elif kind in _CONTAINERS and v: attrs[k] = walk(v)
        return value

    def walk(value):
        kind = type(value)
        if kind is Node: return walk_node(value)
        if kind is Ty: return erase_type(value)
        if kind is list:
            for i, item in enumerate(value):
                if type(item) in _CONTAINERS: value[i] = walk(item)
            return value
        if kind is tuple:
            return tuple(walk(item) if type(item) in _CONTAINERS else item for item in value)
        if kind is dict:
            for k, v in value.items():
                if type(v) in _CONTAINERS: value[k] = walk(v)
            return value
        return value

    program = checker.program
    try:
        program.children = [n for n in program.children if n.value not in bases or n.kind not in _DATA_KINDS]
        walk(program)
        if data is not None:
            # IR lowering re-checks generic data and its recorded arguments.
            for name, value in vars(data).items():
                if name == "declarations":
                    # The source's functions, of which run() made the program's: from here on a
                    # function is only asked for its kind, name and identity. Those that are still
                    # part of the program were walked with it, so a second, superseded copy of
                    # every body stays as it is, like the one data.program holds.
                    for key, declaration in value.items():
                        if declaration.kind != "fn": value[key] = walk(declaration)
                elif name != "program" and type(value) in _CONTAINERS: setattr(data, name, walk(value))
        for table in (checker.records, checker.functions, checker.contexts):
            for name in list(table):
                if name in bases and table is checker.records: del table[name]
                elif type(table[name]) is Node: walk(table[name])
    finally:
        erase_type = walk_node = walk = None  # Release recursive closures and visited nodes.


def _any_named(applications, bases):
    """True if an instance is applied to a distinct type; only then can erasure make two equal."""
    pending = [ty for _, arguments in applications.values() for ty in arguments]
    while pending:
        ty = pending.pop()
        if ty.name in bases: return True
        if ty.elem is not None: pending.append(ty.elem)
        pending += ty.args
    return False


class InstanceClash(Fault):
    """Lowering met two instances that are one type after erasure, as Box(Key) and Box(u64).

    identities holds what they stand for (see _identity), with the instances that these
    in turn need to be one. The fault is an ordinary type mismatch for anyone else.
    """
    def __init__(self, diagnostic, identities):
        super().__init__(diagnostic.code, diagnostic.message, diagnostic.token, diagnostic.hint)
        self.identities = identities


def _identity(data, ty):
    """ty with each instance spelled as its template and arguments, so equal types compare equal."""
    application = data.applications.get(ty.name)
    if application is not None:
        template, arguments = application
        return Ty(template, args=tuple(_identity(data, a) for a in arguments))
    if ty.elem is None and not ty.args: return ty
    return Ty(ty.name, ty.elem and _identity(data, ty.elem), ty.size, tuple(_identity(data, a) for a in ty.args))


def clash(data, errors):
    """The InstanceClash that explains the first error of a lowered program, or None.

    An error that names two instances with one identity is about nothing else: erased,
    they are the same type. A message holds the compiler's own names until lowering ends.
    """
    if not data.may_unify: return None
    def named(error):
        found = {}
        for name in re.findall(r"@data_\d+", error.message):
            if name in data.applications: found.setdefault(_identity(data, Ty(name)), set()).add(name)
        return {identity for identity, names in found.items() if len(names) > 1}
    if not errors or not named(errors[0]): return None
    members = {}
    for name in data.applications: members.setdefault(_identity(data, Ty(name)), []).append(name)
    pending, identities = [i for error in errors for i in named(error)], set()
    while pending:
        identity = pending.pop()
        if identity in identities: continue
        identities.add(identity)
        # Where their arguments or fields name different instances, those are one type too.
        parts = [[*data.applications[name][1], *(f.attrs["type"] for f in data.concrete[name].children)]
                 for name in members[identity]]
        for same in zip(*parts):
            if len(set(same)) > 1: pending += _instances(data, same[0])
    return InstanceClash(errors[0], identities)


def _instances(data, ty):
    """The identities of the instances that ty names."""
    if ty.name in data.applications: return [_identity(data, ty)]
    return [i for part in (ty.elem, *ty.args) if part is not None for i in _instances(data, part)]


def unify_instances(checker, identities):
    """Make the instances of each of these identities one, in a program whose types are erased.

    The instance written without a distinct type stays, or else the first. It is known
    under its erased arguments, which is how a copy of a generic function asks for it, and
    it is printed that way: Box(u64) for a Box(Key), whatever else the program declares.
    """
    data = checker.data
    groups = {}
    for name in data.applications:
        identity = _identity(data, Ty(name))
        if identity in identities: groups.setdefault(identity, []).append(name)
    asked = {instance.name: identity for identity, instance in data.instances.items()}  # as written
    kept = {identity: next((n for n in names if asked[n] == data.applications[n]), names[0])
            for identity, names in groups.items()}
    merged = {name: Ty(kept[identity]) for identity, names in groups.items() for name in names if name != kept[identity]}
    names = {name: ty.name for name, ty in merged.items()}
    for name in [name for name in checker.functions if "@data_" in name]:
        # The functions that dyn() makes are named after the receiver.
        renamed = _RECEIVER.sub(lambda m: m[1] + names.get(m[2], m[2]), name)
        if renamed != name: names[name] = renamed
    program = checker.program
    for name, renamed in names.items():
        fn = checker.functions.pop(name, None)
        if fn is None: continue
        if renamed in checker.functions: program.children = [n for n in program.children if n is not fn]
        else:
            fn.value = renamed
            checker.functions[renamed] = fn
    _replace(checker, merged, names)
    for name in merged:
        for held in (data.applications, data.concrete, checker.records): held.pop(name, None)
    for identity, name in kept.items():
        record = data.concrete[name]
        try: record.attrs["display_name"] = _display(data, identity)
        except Fault: pass  # past the length limit of a display name
    # The table keeps its length, which numbers the instances that lowering adds. The
    # last entry of an instance is its own.
    own = {data.applications[name]: Ty(name) for name in kept.values()}
    stale = {identity: ty for identity, ty in data.instances.items() if identity not in own}
    data.instances = {**stale, **own}


def _display(data, ty):
    """The name of an identity, as GenericData.instantiate gives it."""
    if ty.args and ty.name in data.templates:
        template = data.templates[ty.name]
        return data.display_application(data.source_name(template), [_display(data, a) for a in ty.args], template)
    if ty.name == "buffer": return data.display_application("Buffer", [_display(data, ty.elem)], data.program)
    return data.display_type(ty, None)


_CONTAINERS = frozenset({Ty, Node, list, tuple, dict})
_DATA_KINDS = frozenset({"type", "enum"})
_RECEIVER = re.compile(r"(\$(?:make|static)\$)(@data_\d+)(?=\$|$)")
# Where a node holds the name of an instance or of a function that dyn() made as text.
_NAME_KINDS = frozenset({"name", "record", "function_ref"})
_NAME_ATTRIBUTES = ("enum", "enum_constructor", "dyn_table")
