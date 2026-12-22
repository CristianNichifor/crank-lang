"""Replay shared dyn result lifetimes independently of frontend name resolution."""
from crank_lang.ir.pass_verify import failure


def returned(ir, stage, fn, statement):
    params = fn.attrs["params"]
    if len(params) != 1 or len(statement.children) != 1:
        failure(stage, fn.value, statement, "trait result has no unique lender")
    param, = params
    value, = statement.children
    if param.attrs.get("readonly"):
        maker = ir.functions.get(value.attrs.get("callee"))
        if (value.kind != "call" or not value.attrs.get("dyn_made") or len(value.children) != 2
                or not maker or len(maker.attrs["params"]) != 1 or not maker.attrs["params"][0].attrs.get("readonly")):
            failure(stage, fn.value, value, "trait result lacks a shared receiver constructor")
        value = value.children[1]
    elif param.attrs["type"] != fn.attrs["return"] or param.attrs.get("mutable"):
        failure(stage, fn.value, value, "trait result requires a shared lender")
    if (value.kind != "name" or value.value != param.value
            or ir.binding_info and value.attrs.get("binding") != param.attrs.get("binding")):
        failure(stage, fn.value, value, "trait result escapes the caller's lender")


def bound(ir, stage, name, call, args, identity):
    if not ir.binding_info:  # Specialization precedes binding allocation.
        return
    if (identity is None or not call.attrs.get("dyn_local") or len(args) != 1
            or args[0].kind != "name" or args[0].attrs.get("binding") not in ir.binding_info):
        failure(stage, name, call, "returned trait view lacks a bound lender")
    lender = args[0].attrs["binding"]
    info = ir.binding_info[lender]
    roots = info.get("origins", {lender})
    if not roots.issubset(ir.binding_info[identity].get("origins", ())):
        failure(stage, name, call, "returned trait view omits its lender origin")
