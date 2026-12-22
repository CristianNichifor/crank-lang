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
        if len(fn.attrs["params"]) != 1:
            failure(stage, fn.value, value, "trait result has no unique lender")
        param, = fn.attrs["params"]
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
    if exclusive:
        args = _exclusive_args(ir, stage, name, call, args, identity)
    target = ir.functions[ir.call_parts(call)[0]]
    params = target.attrs["params"]
    if identity not in ir.binding_info or not call.attrs.get("dyn_local") or len(args) != len(params):
        failure(stage, name, call, "returned trait view lacks a bound lender")
    found = False
    for param, arg in zip(params, args):
        if not exclusive and not param.attrs.get("readonly") and param.attrs["type"] != target.attrs["return"]:
            continue
        found = True
        arg = _lender_root(ir, stage, name, arg)
        lender = arg.attrs.get("binding")
        if arg.kind != "name" or lender not in ir.binding_info:
            failure(stage, name, call, "returned trait view requires a named lender")
        roots = ir.binding_info[lender].get("origins", {lender})
        if not roots.issubset(ir.binding_info[identity].get("origins", ())):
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


def _exclusive_args(ir, stage, name, call, args, identity):
    if len(args) != 1 or identity not in ir.binding_info:
        failure(stage, name, call, "exclusive trait result lacks a unique lender")
    arg, = args
    if arg.kind == "prefix" and arg.value == "mut" and len(arg.children) == 1:
        return arg.children
    if not arg.attrs.get("dyn_forwarded") or arg.attrs.get("resolved") != call.attrs["resolved"]:
        failure(stage, name, call, "exclusive trait result lacks a forwarded lender")
    return args
