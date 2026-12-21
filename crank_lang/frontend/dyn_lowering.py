"""Checked lowering for borrowed trait views.

One method travels directly as a code word. Larger interfaces use a static
table of typed code words per (trait, concrete type). In either case the
first word holds the borrowed address and only a matching adapter restores
its concrete type.
"""
from crank_lang.frontend.frontend import ENV_POINTER, VOID, Node, Ty, function_type

_ENV = Ty(ENV_POINTER)


def _field(token, name, ty):
    return Node("field", token, name, attrs=dict(type=ty, mutable=False, private=False))


def _record(checker, token, name, fields, **attrs):
    record = Node("type", token, name, fields, attrs)
    checker.records[name] = record
    checker.program.children.append(record)


def _argument_types(checker, tag):
    return [p.attrs["type"] for p in checker.trait_dispatch[tag].attrs["params"][2:]]


def _fields(checker, ty):
    # The source checker has already bounded the depth and scalar leaf count.
    return checker.records[ty.name].children if ty.name in checker.records else ()


def _leaves(checker, ty, path=()):
    """The signature and caller must agree on every leaf, including repeated subrecords."""
    fields = _fields(checker, ty)
    if not fields:
        yield path, ty
    for field in fields:
        yield from _leaves(checker, field.attrs["type"], path + (field.value,))


def declare(checker, view, exclusive):
    """Create the private view and, for multiple methods, its table type."""
    tags = checker.dyn_views[view.name]
    slots = []
    for i, tag in enumerate(tags):
        method = checker.trait_dispatch[tag]
        # Keep the indirect ABI scalar. The generated caller takes source values
        # once, then projects their fields. Only the matching adapter rebuilds them.
        words = [_ENV]
        for ty in _argument_types(checker, tag):
            words.extend(leaf for _, leaf in _leaves(checker, ty))
        signature = function_type(tuple(words), method.attrs["return"])
        slots.append(_field(method.token, "code" if len(tags) == 1 else f"code{i}", signature))
    token = slots[0].token
    if len(tags) > 1:
        _record(checker, token, view.name + "$table", slots)
        slots = [_field(token, "table", _ENV)]
    _record(checker, token, view.name, [_field(token, "env", _ENV), *slots], dyn_methods=tags,
            **({"dyn_mut": True} if exclusive else {}))


def _param(token, name, ty, readonly=False, mutable=False):
    return Node("param", token, name, attrs=dict(type=ty, mutable=mutable, comptime=False, readonly=readonly))


def _function(checker, token, name, params, result, value, *, before=()):
    statement = Node("expr" if result == VOID else "return", token, children=[value])
    function = Node("fn", token, name, [*before, statement],
                    {"params": params, "return": result, "using": None, "constraints": []})
    checker.functions[name] = function
    checker.program.children.append(function)
    return name


def _operands(token, types):
    params = [_param(token, f"$arg{i}", ty) for i, ty in enumerate(types)]
    return params, [Node("name", token, p.value) for p in params]


def _entry(checker, token, name, concrete, slot, signature):
    params, values = _operands(token, signature.args[1:])
    words = iter(values)
    def rebuild(ty):
        fields = _fields(checker, ty)
        if not fields: return next(words)
        literal = {f.value: rebuild(f.attrs["type"]) for f in fields}
        return Node("record", token, ty.name, attrs={"fields": literal})
    args = [rebuild(ty) for ty in _argument_types(checker, slot.method)]
    # The adapter's environment came from a borrowed parameter of exactly this type.
    receiver = Node("call", token, children=[Node("name", token, "closure_env_read"),
                                            Node("name", token, "$address"), Node("name", token, concrete.name)])
    if slot.requires_mut:
        # Only the adapter paired with a writable receiver may recover a
        # writable place. Read-only slots always reborrow through a shared ref.
        receiver.attrs.update(mut_place=True, dyn_mut_receiver=True)
        receiver = Node("prefix", token, "mut", [Node("deref", token, children=[receiver])])
    call = Node("call", token, children=[Node("name", token, slot.function), receiver, *args])
    adapter = _function(checker, token, name, [_param(token, "$address", _ENV), *params],
                        signature.elem, call)
    # Typed slots use their full result ABI even when direct calls can specialize.
    checker.functions[adapter].attrs["indirect_target"] = True
    return Node("function_ref", token, adapter)


def maker(checker, view, table, token):
    """Construct one immutable table and one receiver loan per pair."""
    concrete = table.concrete
    name = f"{view.name}$make${concrete.name}"
    if name in checker.functions:
        return name
    loan = Node("prefix", token, "ref", [Node("name", token, "$receiver")])
    exclusive = checker.records[view.name].attrs.get("dyn_mut", False)
    if exclusive:
        loan.attrs["mut_place"] = True
    erased = Node("call", token, children=[Node("name", token, "closure_env_read"), loan],
                  attrs={"dyn_receiver": concrete})
    if exclusive:
        erased.attrs["mut_place"] = True
    fields = {"env": erased}
    if len(table.slots) == 1:
        ty = checker.records[view.name].children[1].attrs["type"]
        fields["code"] = _entry(checker, token, name + "$entry", concrete, table.slots[0], ty)
    else:
        layout = checker.records[view.name + "$table"]
        entries = {}
        for i, (field, slot) in enumerate(zip(layout.children, table.slots, strict=True)):
            entries[field.value] = _entry(checker, token, f"{name}$entry{i}", concrete, slot, field.attrs["type"])
        literal = Node("record", token, layout.value, attrs={"fields": entries})
        fields["table"] = Node("call", token, children=[Node("name", token, "closure_env_read"), literal],
                               attrs={"dyn_table": name})
    value = Node("record", token, view.name, attrs={"fields": fields})
    param = _param(token, "$receiver", concrete, readonly=not exclusive, mutable=exclusive)
    return _function(checker, token, name, [param], view, value)


def caller(checker, view, tag, token):
    """One typed indirect call site per declaring method, shared by all receivers."""
    record = checker.records[view.name]
    tags = record.attrs["dyn_methods"]
    index = tags.index(tag)
    name = view.name + "$call" + (str(index) if len(tags) > 1 else "")
    if name in checker.functions:
        return name

    def read(field):
        base = Node("name", token, "$view", attrs={"dyn_argument": True})
        return Node("member", token, field, [base])

    env = read("env")
    if len(tags) == 1:
        code = read("code")
        signature = record.children[1].attrs["type"]
    else:
        layout = checker.records[view.name + "$table"]
        field = layout.children[index]
        signature = field.attrs["type"]
        table = Node("call", token, children=[Node("name", token, "closure_env_read"), read("table"),
                                               Node("name", token, layout.value)])
        code = Node("member", token, field.value, [table])
    params, values = _operands(token, _argument_types(checker, tag))
    args = []
    for param, value in zip(params, values):
        for path, _ in _leaves(checker, param.attrs["type"]):
            part = Node("name", token, value.value) if path else value
            for field in path:
                part = Node("member", token, field, [part])
            args.append(part)
    bind = Node("bind", token, "$code", [code], dict(mutable=False, type=None))
    call = Node("call", token, children=[Node("name", token, "$code"), env, *args])
    return _function(checker, token, name, [_param(token, "$view", view), *params], signature.elem,
                     call, before=(bind,))
