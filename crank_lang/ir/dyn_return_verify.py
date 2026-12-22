"""Replay borrowed dyn result lifetimes independently of frontend name resolution."""
from crank_lang.ir.pass_verify import failure


def _lender_root(ir, stage, name, value):
    """Replay only stable named record fields, never an index or temporary."""
    while value.kind == "member":
        base = value.children[0] if len(value.children) == 1 else None
        ty = base and base.attrs.get("resolved")
        record = ty and ir.records.get(ty.name)
        if (not record or record.kind != "type" or not any(
                f.value == value.value and f.attrs["type"] == value.attrs.get("resolved")
                for f in record.children)):
            failure(stage, name, value, "trait result has an invalid lender projection")
        value = base
    return value


def returned(ir, stage, fn, statement):
    if len(statement.children) != 1:
        failure(stage, fn.value, statement, "trait result has no lender")
    value, = statement.children
    if fn.attrs["return"].name.startswith("mutdyn$"):
        param = _exclusive_parameter(stage, fn, value)
        value = _exclusive_lender(ir, stage, fn, param, value)
        if (value.kind != "name" or value.value != param.value
                or ir.binding_info and value.attrs.get("binding") != param.attrs.get("binding")):
            failure(stage, fn.value, value, "trait result escapes its exclusive lender")
        return
    constructed = value.kind == "call"
    if constructed:
        maker = ir.functions.get(value.attrs.get("callee"))
        if (not value.attrs.get("dyn_made") or len(value.children) != 2
                or not maker or len(maker.attrs["params"]) != 1 or not maker.attrs["params"][0].attrs.get("readonly")):
            failure(stage, fn.value, value, "trait result lacks a shared receiver constructor")
        value = _lender_root(ir, stage, fn.value, value.children[1])
    param = next((p for p in fn.attrs["params"] if p.value == value.value), None)
    if (value.kind != "name" or not param or param.attrs["mutable"]
            or (not param.attrs.get("readonly") if constructed else param.attrs["type"] != fn.attrs["return"])
            or ir.binding_info and value.attrs.get("binding") != param.attrs.get("binding")):
        failure(stage, fn.value, value, "trait result escapes the caller's lender")


def bound(ir, stage, name, call, args, identity):
    if not ir.binding_info:  # Specialization precedes binding allocation.
        return
    exclusive = call.attrs["resolved"].name.startswith("mutdyn$")
    target = ir.functions[ir.call_parts(call)[0]]
    params = target.attrs["params"]
    if identity not in ir.binding_info or not call.attrs.get("dyn_local") or len(args) != len(params):
        failure(stage, name, call, "returned trait view lacks a bound lender")
    source = _exclusive_parameter(stage, target, call) if exclusive else None
    found = False
    for param, arg in zip(params, args):
        if exclusive:
            if param is not source: continue
            arg = _exclusive_argument(stage, name, call, param, arg)
        elif not param.attrs.get("readonly") and param.attrs["type"] != target.attrs["return"]:
            continue
        found = True
        arg = _lender_root(ir, stage, name, arg)
        lender = arg.attrs.get("binding")
        if (arg.kind != "name" or lender not in ir.binding_info
                or ir.binding_info[lender]["name"] != arg.value
                or ir.binding_info[lender]["type"] != arg.attrs.get("resolved")):
            failure(stage, name, call, "returned trait view requires a named lender")
        roots = ir.binding_info[lender].get("origins", {lender})
        if not roots or not roots.issubset(ir.binding_info[identity].get("origins", ())):
            failure(stage, name, call, "returned trait view omits its lender origin")
    if not found:
        failure(stage, name, call, "returned trait view lacks a shared lender")


def _exclusive_lender(ir, stage, fn, param, value):
    if param.attrs.get("dyn_mut") and param.attrs["type"] == fn.attrs["return"]:
        return value
    maker = ir.functions.get(value.attrs.get("callee"))
    if (not param.attrs.get("mutable") or value.kind != "call" or not value.attrs.get("dyn_made")
            or len(value.children) != 2 or not maker or len(maker.attrs["params"]) != 1
            or not maker.attrs["params"][0].attrs.get("mutable")
            or maker.attrs["return"] != fn.attrs["return"]):
        failure(stage, fn.value, value, "trait result lacks a mutable lender constructor")
    loan = value.children[1]
    if loan.kind != "prefix" or loan.value != "mut" or len(loan.children) != 1:
        failure(stage, fn.value, loan, "trait result lacks its mutable lender")
    return _lender_root(ir, stage, fn.value, loan.children[0])


def _exclusive_parameter(stage, fn, value):
    from crank_lang.frontend.frontend import _PLAIN_SCALARS
    lenders = []
    for param in fn.attrs["params"]:
        if param.attrs.get("mutable") or param.attrs.get("dyn_mut"):
            lenders.append(param)
        elif param.attrs.get("readonly") or param.attrs["type"].name not in _PLAIN_SCALARS:
            failure(stage, fn.value, value, "exclusive lender has a non-scalar sibling")
    if len(lenders) != 1:
        failure(stage, fn.value, value, "exclusive trait result lacks a unique lender")
    return lenders[0]


def _exclusive_argument(stage, name, call, param, arg):
    if param.attrs.get("mutable"):
        if arg.kind != "prefix" or arg.value != "mut" or len(arg.children) != 1:
            failure(stage, name, call, "exclusive trait result lacks a mutable lender")
        return arg.children[0]
    if not arg.attrs.get("dyn_forwarded") or arg.attrs.get("resolved") != call.attrs["resolved"]:
        failure(stage, name, call, "exclusive trait result lacks a forwarded lender")
    return arg
