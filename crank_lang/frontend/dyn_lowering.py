"""Checked lowering for the one-method, call-scoped shared trait view.

A one-entry table can travel as its code word. The companion word is the
address of the borrowed concrete place. Code and address are constructed
together, and only the corresponding adapter restores the concrete type.
"""
from crank_lang.frontend.frontend import ENV_POINTER, VOID, Node, Ty, function_type

_ENV = Ty(ENV_POINTER)


def declare(checker, trait, view):
    """Create a private two-word record after checking the trait surface."""
    tag = checker.dyn_views[view.name]
    method = checker.trait_dispatch[tag]
    params = method.attrs["params"][2:]  # skip comptime Self and receiver
    signature = function_type((_ENV, *(p.attrs["type"] for p in params)), method.attrs["return"])
    fields = [Node("field", method.token, key, attrs=dict(type=ty, mutable=False, private=False))
              for key, ty in (("env", _ENV), ("code", signature))]
    record = Node("type", method.token, view.name, fields, dict(dyn_method=tag))
    checker.records[view.name] = record
    checker.program.children.append(record)


def _param(token, name, ty, readonly=False):
    return Node("param", token, name, attrs=dict(type=ty, mutable=False, comptime=False, readonly=readonly))


def _function(checker, token, name, params, result, value, *, before=()):
    statement = Node("expr" if result == VOID else "return", token, children=[value])
    function = Node("fn", token, name, [*before, statement],
                    {"params": params, "return": result, "using": None, "constraints": []})
    checker.functions[name] = function
    checker.program.children.append(function)
    return name


def _operands(token, signature):
    params = [_param(token, f"$arg{i}", ty) for i, ty in enumerate(signature.args[1:])]
    return params, [Node("name", token, p.value) for p in params]


def maker(checker, view, table, token):
    """Build the private adapter and view constructor once per concrete type."""
    concrete = table.concrete
    name = f"{view.name}$make${concrete.name}"
    if name in checker.functions:
        return name
    record = checker.records[view.name]
    tag = record.attrs["dyn_method"]
    slot = table.slots[table.index(*tag, mutable=False)]
    signature = record.children[1].attrs["type"]
    params, args = _operands(token, signature)
    # The adapter's environment came from a ref parameter of exactly this type.
    receiver = Node("call", token, children=[Node("name", token, "closure_env_read"),
                                            Node("name", token, "$address"), Node("name", token, concrete.name)])
    call = Node("call", token, children=[Node("name", token, slot.function), receiver, *args])
    adapter = _function(checker, token, name + "$entry", [_param(token, "$address", _ENV), *params],
                        signature.elem, call)
    loan = Node("prefix", token, "ref", [Node("name", token, "$receiver")])
    erased = Node("call", token, children=[Node("name", token, "closure_env_read"), loan],
                  attrs={"dyn_receiver": concrete})
    value = Node("record", token, view.name, attrs={"fields": {
        "env": erased, "code": Node("function_ref", token, adapter)}})
    return _function(checker, token, name, [_param(token, "$receiver", concrete, readonly=True)], view, value)


def caller(checker, view, tag, token):
    """One typed indirect call site per trait, independent of concrete type."""
    name = view.name + "$call"
    if name in checker.functions:
        return name
    record = checker.records[view.name]
    if record.attrs["dyn_method"] != tag:
        checker.fail("E228", "Method outside borrowed trait", record)
    signature = record.children[1].attrs["type"]
    params, args = _operands(token, signature)

    def read(field):
        base = Node("name", token, "$view", attrs={"dyn_argument": True})
        return Node("member", token, field, [base])

    code, env = read("code"), read("env")
    bind = Node("bind", token, "$code", [code], dict(mutable=False, type=None))
    call = Node("call", token, children=[Node("name", token, "$code"), env, *args])
    return _function(checker, token, name, [_param(token, "$view", view), *params], signature.elem,
                     call, before=(bind,))
