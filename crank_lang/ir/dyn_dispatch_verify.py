"""Replay the private dyn ABI before trusting an erased receiver address."""
from re import fullmatch

from crank_lang.frontend.frontend import ENV_POINTER, Ty, dyn_loan_result
from crank_lang.ir.pass_verify import failure

_ENV = Ty(ENV_POINTER)


def _require(stage, fn, node, condition, message):
    if not condition:
        failure(stage, fn.value, node, "dynamic dispatch " + message)


def _operand(stage, fn, node, kind, value=None, count=1):
    _require(stage, fn, node, node.kind == kind and len(node.children) == count
             and (value is None or value == node.value), f"expected {kind} {value or ''}".rstrip())
    return node.children[0]


def _parameter(stage, fn, node):
    params = fn.attrs.get("params")
    _require(stage, fn, node, params and node.kind == "name" and node.value == params[0].value
             and node.attrs.get("binding") == params[0].attrs.get("binding")
             and node.attrs.get("resolved") == params[0].attrs["type"], "lost its receiver parameter")


def _erase_call(stage, fn, node, count, result):
    target = _operand(stage, fn, node, "call", count=count)
    _require(stage, fn, node, target.value == node.attrs.get("callee") == "closure_env_read"
             and node.attrs.get("resolved") == result, "invalid environment conversion")
    return node.children[1]


def _entry(ir, stage, fn, concrete, tag, exclusive):
    params = fn.attrs["params"]
    _require(stage, fn, fn, params and params[0].attrs["type"] == _ENV and len(fn.children) == 1
             and fn.attrs.get("indirect_target"), "invalid entry")
    if dyn_loan_result(fn.attrs["return"]):
        _require(stage, fn, fn, fn.attrs.get("dyn_loan") == "adapter"
                 and all(p.attrs["type"].name != "slice" for p in params), "invalid borrowed adapter")
    statement = fn.children[0]
    _require(stage, fn, statement, len(statement.children) == 1, "missing implementation call")
    call = statement.children[0]
    _require(stage, fn, call, call.kind == "call" and len(call.children) >= 2, "missing implementation")
    target, operands = ir.call_parts(call)
    impl = ir.functions.get(target)
    _require(stage, fn, call, impl and impl.attrs["params"] and target == call.attrs.get("callee"),
             "unresolved implementation")
    if ir.binding_info and dyn_loan_result(fn.attrs["return"]):
        from crank_lang.semantics.origins import STATIC
        for function in (fn, impl):
            origins = function.attrs.get("return_origins")
            _require(stage, fn, call, origins is not None and set(origins) <= {0, STATIC},
                     "borrowed method has an unrelated result origin")
    receiver = impl.attrs["params"][0]
    method = impl.attrs.get("trait_dispatch") if impl.attrs.get("trait_default") else impl.attrs.get("trait_impl")
    _require(stage, fn, call, method == tag and receiver.attrs["type"] == concrete
             and impl.attrs.get("trait_self", concrete) == concrete, "wrong method or receiver type")
    mutable = bool(receiver.attrs.get("mutable"))
    _require(stage, fn, call, (not mutable or (exclusive and not dyn_loan_result(fn.attrs["return"]))) and bool(receiver.attrs.get("readonly")) != mutable,
             "wrong receiver mode")
    place = _operand(stage, fn, operands[0], "prefix", "mut") if mutable else operands[0]
    cast = _operand(stage, fn, place, "deref")
    _require(stage, fn, cast, bool(cast.attrs.get("dyn_mut_receiver")) == mutable
             and bool(cast.attrs.get("mut_place")) == mutable, "wrong restored receiver mode")
    address = _erase_call(stage, fn, cast, 3, Ty("ref", concrete))
    _require(stage, fn, cast, cast.children[2].value == concrete.name, "wrong restored receiver type")
    _parameter(stage, fn, address)
    return mutable


def _maker(ir, stage, fn, view, tags, params, checked):
    exclusive = bool(view.attrs.get("dyn_mut"))
    _require(stage, fn, fn, len(params) == 1 and len(fn.children) == 1, "invalid maker")
    param = params[0]
    concrete = param.attrs["type"]
    _require(stage, fn, fn, fn.value == f"{view.value}$make${concrete.name}"
             and concrete.name in ir.records and bool(param.attrs.get("mutable")) == exclusive
             and bool(param.attrs.get("readonly")) != exclusive, "wrong maker receiver")
    record = _operand(stage, fn, fn.children[0], "return")
    fields = record.attrs.get("fields", {})
    _require(stage, fn, record, record.kind == "record" and record.value == view.value
             and record.attrs.get("resolved") == Ty(view.value)
             and set(fields) == {"env", "code" if len(tags) == 1 else "table"}, "invalid view record")
    env = fields["env"]
    loan = _erase_call(stage, fn, env, 2, _ENV)
    _require(stage, fn, env, env.attrs.get("dyn_receiver") == concrete
             and bool(env.attrs.get("mut_place")) == exclusive and bool(loan.attrs.get("mut_place")) == exclusive,
             "wrong erased receiver")
    _parameter(stage, fn, _operand(stage, fn, loan, "prefix", "ref"))
    if len(tags) == 1:
        _slot(ir, stage, fn, view.children[1], fields["code"], concrete, tags[0], exclusive, "")
    else:
        _table(ir, stage, fn, fields["table"], view, concrete, checked)


def _slot(ir, stage, fn, field, slot, concrete, tag, exclusive, suffix):
    name = fn.value + "$entry" + suffix
    entry = ir.functions.get(name)
    _require(stage, fn, fn, entry and slot and slot.kind == "function_ref" and slot.value == name
             and field.value == "code" + suffix and field.attrs["type"] == slot.attrs.get("resolved"),
             "wrong table entry")
    mutable = _entry(ir, stage, entry, concrete, tag, exclusive)
    if exclusive:
        view = fn.value.split("$make$", 1)[0]
        caller = ir.functions.get(view + "$call" + suffix)
        if caller:
            params = caller.attrs.get("params")
            _require(stage, fn, caller, params and bool(params[0].attrs.get("dyn_write")) == mutable,
                     "caller lost the receiver write mode")


def _table(ir, stage, fn, table, view, concrete, checked):
    if fn.value in checked:
        return
    checked.add(fn.value)
    tags = view.attrs["dyn_methods"]
    exclusive = view.attrs.get("dyn_mut")
    literal = _erase_call(stage, fn, table, 2, _ENV)
    layout = ir.records.get(view.value + "$table")
    fields = literal.attrs.get("fields", {})
    _require(stage, fn, table, table.attrs.get("dyn_table") == fn.value and layout
             and literal.kind == "record" and literal.value == layout.value
             and literal.attrs.get("resolved") == Ty(layout.value)
             and set(fields) == {f.value for f in layout.children}, "wrong table")
    _require(stage, fn, table, len(layout.children) >= len(tags), "missing method slot")
    for i, tag in enumerate(tags):
        _slot(ir, stage, fn, layout.children[i], fields.get(f"code{i}"), concrete, tag, exclusive, str(i))
    for field in layout.children[len(tags):]:
        parent = ir.records.get("dyn$" + field.value.removeprefix("$up$"))
        ref = fields[field.value]
        getter = ir.functions.get(ref.value)
        _require(stage, fn, ref, parent and set(parent.attrs.get("dyn_methods", ())) <= set(tags)
                 and getter and ref.kind == "function_ref" and len(getter.children) == 1
                 and ref.value == parent.value + "$static$" + concrete.name, "wrong parent table")
        value = _operand(stage, getter, getter.children[0], "return")
        _table(ir, stage, getter, value, parent, concrete, checked)


def _upcast(ir, stage, fn, target, param):
    source = ir.records.get(param.attrs["type"].name)
    tags = source and source.attrs.get("dyn_methods")
    wanted = target.attrs["dyn_methods"]
    _require(stage, fn, fn, tags and set(wanted) <= set(tags) and fn.children
             and fn.value == source.value + "$up$" + target.value, "wrong parent view")
    literal = _operand(stage, fn, fn.children[-1], "return")
    fields = literal.attrs.get("fields", {})
    many = len(wanted) > 1
    _require(stage, fn, literal, literal.kind == "record" and literal.value == target.value
             and set(fields) == {"env", "table" if many else "code"}, "invalid parent descriptor")
    _parameter(stage, fn, _operand(stage, fn, fields["env"], "member", "env"))
    if many:
        member = _operand(stage, fn, fn.children[0], "bind", "$get")
        getter = _operand(stage, fn, fields["table"], "call", count=2)
        _require(stage, fn, getter, getter.value == "$get" and fields["table"].attrs.get("indirect"),
                 "invalid parent table lookup")
        expected = "$up$" + target.value[4:]
    else:
        member = fields["code"]
        expected = "code" if len(tags) == 1 else f"code{tags.index(wanted[0])}"
    base = _operand(stage, fn, member, "member", expected)
    if len(tags) > 1:
        cast = _operand(stage, fn, base, "deref")
        table = _erase_call(stage, fn, cast, 3, Ty("ref", Ty(source.value + "$table")))
        base = _operand(stage, fn, table, "member", "table")
    _parameter(stage, fn, base)


def borrowed_binding(ir, stage, fn, node, args, identity):
    if not ir.binding_info or identity is None:
        return
    _require(stage, fn, node, args, "missing method receiver")
    place = args[0]
    while place.kind == "member" and place.children:
        place = place.children[0]
    source = place.attrs.get("binding")
    roots = ir.binding_info.get(source, {}).get("origins", {source})
    if args[0].attrs.get("resolved", Ty("")).name.startswith("mutdyn$"):
        roots = roots | {source}
    _require(stage, fn, node, place.kind == "name" and source in ir.binding_info and roots
             and roots.issubset(ir.binding_info.get(identity, {}).get("origins", ())),
             "method result omits the receiver origin")


def verify(ir, stage):
    checked = set()
    for name, fn in ir.functions.items():
        if not name.startswith(("dyn$", "mutdyn$")):
            continue
        params = fn.attrs["params"]
        view = ir.records.get(fn.attrs["return"].name)
        if view and view.attrs.get("dyn_methods"):
            _require(stage, fn, view, len(view.children) == 2 and view.children[0].value == "env"
                     and view.children[0].attrs["type"] == _ENV, "invalid view layout")
            if name.startswith(view.value + "$make$"):
                _maker(ir, stage, fn, view, view.attrs["dyn_methods"], params, checked)
            elif name.endswith("$up$" + view.value) and params:
                _upcast(ir, stage, fn, view, params[0])
        if not params or not fullmatch(r".+\$call[0-9]*", name):
            continue
        view = ir.records.get(params[0].attrs["type"].name)
        tags = view and view.attrs.get("dyn_methods")
        _require(stage, fn, fn, tags and len(fn.children) == 2, "invalid caller")
        if dyn_loan_result(fn.attrs["return"]):
            _require(stage, fn, fn, not params[0].attrs.get("dyn_write") and fn.attrs.get("dyn_loan") == "caller"
                     and all(p.attrs["type"].name != "slice" for p in params)
                     and (not ir.binding_info or fn.attrs.get("return_origins") == [0]),
                     "lost the borrowed method lender")
        bind, result = fn.children
        code = _operand(stage, fn, bind, "bind", "$code")
        suffix = name.removeprefix(view.value + "$call")
        _require(stage, fn, code, name.startswith(view.value + "$call")
                 and (suffix == "" if len(tags) == 1 else suffix in map(str, range(len(tags)))), "invalid caller index")
        base = _operand(stage, fn, code, "member", "code" + suffix)
        if len(tags) > 1:
            cast = _operand(stage, fn, base, "deref")
            table = _erase_call(stage, fn, cast, 3, Ty("ref", Ty(view.value + "$table")))
            base = _operand(stage, fn, table, "member", "table")
        _parameter(stage, fn, base)
        _require(stage, fn, result, len(result.children) == 1, "missing method call")
        call = result.children[0]
        _require(stage, fn, call, call.kind == "call" and call.attrs.get("indirect")
                 and len(call.children) >= 2 and call.children[0].value == bind.value,
                 "method bypasses table slot")
        _parameter(stage, fn, _operand(stage, fn, call.children[1], "member", "env"))
