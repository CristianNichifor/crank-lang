"""Replay shared dyn result lifetimes independently of frontend name resolution."""
from crank_lang.ir.pass_verify import failure


def returned(ir, stage, fn, statement):
    if len(statement.children) != 1:
        failure(stage, fn.value, statement, "trait result has no lender")
    value, = statement.children
    constructed = value.kind == "call"
    if constructed:
        maker = ir.functions.get(value.attrs.get("callee"))
        if (not value.attrs.get("dyn_made") or len(value.children) != 2
                or not maker or len(maker.attrs["params"]) != 1 or not maker.attrs["params"][0].attrs.get("readonly")):
            failure(stage, fn.value, value, "trait result lacks a shared receiver constructor")
        value = value.children[1]
    param = next((p for p in fn.attrs["params"] if p.value == value.value), None)
    if (value.kind != "name" or not param or param.attrs["mutable"]
            or (not param.attrs.get("readonly") if constructed else param.attrs["type"] != fn.attrs["return"])
            or ir.binding_info and value.attrs.get("binding") != param.attrs.get("binding")):
        failure(stage, fn.value, value, "trait result escapes the caller's lender")


def bound(ir, stage, name, call, args, identity):
    if not ir.binding_info:  # Specialization precedes binding allocation.
        return
    target = ir.functions[ir.call_parts(call)[0]]
    params = target.attrs["params"]
    if identity not in ir.binding_info or not call.attrs.get("dyn_local") or len(args) != len(params):
        failure(stage, name, call, "returned trait view lacks a bound lender")
    found = False
    for param, arg in zip(params, args):
        if not param.attrs.get("readonly") and param.attrs["type"] != target.attrs["return"]:
            continue
        found = True
        lender = arg.attrs.get("binding")
        if arg.kind != "name" or lender not in ir.binding_info:
            failure(stage, name, call, "returned trait view requires a named lender")
        roots = ir.binding_info[lender].get("origins", {lender})
        if not roots.issubset(ir.binding_info[identity].get("origins", ())):
            failure(stage, name, call, "returned trait view omits its lender origin")
    if not found:
        failure(stage, name, call, "returned trait view lacks a shared lender")
