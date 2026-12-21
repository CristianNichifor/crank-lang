"""Opt-in lowering of checked trait calls to a shared indirect site per slot.

Only a checked receiver loan may become the environment word. Its paired
function reference restores the exact record type before calling the original
implementation. Neither value can be stored or named in the input program.
"""
from crank_lang.frontend._borrowed_dispatch import _Layouts, _validate_target
from crank_lang.frontend.frontend import Node, Ty, borrowed_type, function_type
from crank_lang.ir.ir import Lowerer
from crank_lang.ir.ir_verify import addressable, verify_ir

_ENV = Ty("EnvPtr")


def _convert(value, ty, mutable):
    return Node("call", value.token, None, [Node("name", value.token, "closure_env_read"), value],
                dict(resolved=ty, callee="closure_env_read", mut_place=mutable))


def _forward(ir, name, token, types, result, body):
    """Build a single-return forwarding function with fresh parameter bindings."""
    while name in ir.functions or name in ir.foreign_functions:
        name += "_"
    params, values = [], []
    start = max(ir.binding_info, default=0) + 1
    for i, ty in enumerate(types):
        binding = start + i
        arg = f"arg{i}"
        ir.binding_info[binding] = dict(name=arg, type=ty, kind="parameter", parameter=i, mutable=False, token=token)
        params.append(Node("param", token, arg, attrs=dict(binding=binding, type=ty, mutable=False, comptime=False)))
        values.append(Node("name", token, arg, attrs=dict(binding=binding, resolved=ty)))
    ret = Node("return", token, None, [body(*values)])
    attrs = {"params": params, "return": result, "using": None, "constraints": []}
    ir.functions[name] = Node("fn", token, name, [ret], attrs)
    ir.program.children.append(ir.functions[name])
    return name


def _route(ir, i, token, signature):
    def invoke(fn, *args):
        return Node("call", token, None, [fn, *args],
                    dict(indirect=True, resolved=signature.elem, callee=f"fn value {fn.value}"))
    return _forward(ir, f"__borrow_route_{i}", token, (signature, *signature.args), signature.elem, invoke)


def _thunk(ir, i, target, concrete, mutable, signature):
    token = ir.functions[target].token

    def invoke(address, *args):
        ref = _convert(address, Ty("ref", concrete), mutable)
        receiver = Node("deref", token, None, [ref],
                        dict(resolved=concrete, borrowed_projection=True, mut_through=mutable))
        if mutable:
            receiver = Node("prefix", token, "mut", [receiver])
        return Node("call", token, None, [Node("name", token, target), receiver, *args],
                    dict(resolved=signature.elem, callee=target))

    thunk = _forward(ir, f"__borrow_thunk_{concrete}_{i}", token, signature.args, signature.elem, invoke)
    # A function value carries its full typed result ABI. Backends can still
    # specialize direct calls to the implementation and to the route.
    ir.functions[thunk].attrs["indirect_target"] = True
    return thunk


def _dispatch(call, route, thunk, signature, ty, mutable):
    receiver = call.children[1].children[0] if mutable else call.children[1]
    loan = Node("prefix", call.token, "ref", [receiver], dict(resolved=Ty("ref", ty), mut_place=mutable))
    ref = Node("function_ref", call.token, thunk, attrs=dict(resolved=signature))
    call.children[0].value = call.attrs["callee"] = route
    call.children[1:2] = [ref, _convert(loan, _ENV, mutable)]


def _temporary(ir, i, token, ty, signature, route, thunk):
    # A shared method may accept a temporary, e.g. Trait.read(make_record()).
    # Materialize it in a parameter exactly once before borrowing its address.
    def invoke(receiver, *args):
        call = Node("call", token, None, [Node("name", token, route), receiver, *args],
                    dict(resolved=signature.elem, callee=route))
        _dispatch(call, route, thunk, signature, ty, False)
        return call

    return _forward(ir, f"__borrow_temp_{ty}_{i}", token, (ty, *signature.args[1:]), signature.elem, invoke)


def _select(lowerer, selection, layouts, slots, selected):
    checker = lowerer.checker
    for name in selection.records:
        ty = Ty(name)
        record = checker.records.get(name)
        if not record or record.kind != "type" or not checker.plain_value(ty):
            raise ValueError(f"{name}: expected a plain concrete record")
        table = layouts.table(selection.trait, ty)
        if not table.slots:
            raise ValueError(f"{selection.trait}: trait has no dispatchable methods")
        for slot in table.slots:
            # One slot per declaring trait and method. Siblings can share
            # inherited methods even when their local slot numbers differ.
            i = slots.setdefault(slot.method, len(slots))
            params, result, _ = _validate_target(table, slot, allow_records=True, allow_ref_result=True)
            signature = function_type((_ENV, *(p[0] for p in params[1:])), result)
            # A default method may never have been instantiated. Do not
            # introduce dead specializations or reorder existing diagnostics.
            key = lowerer.specializations.get((slot.function, slot.bindings))
            if key is not None:
                entry = i, ty, slot.requires_mut, signature
                if selected.setdefault(key, entry) != entry:
                    raise ValueError("conflicting borrowed dispatch targets")


def apply_borrowed_dispatch(lowerer, selections):
    """Resolve all selections before rewriting any checked calls."""
    ir = lowerer.ir
    layouts = _Layouts(lowerer.checker)
    slots, selected = {}, {}
    for selection in selections:
        _select(lowerer, selection, layouts, slots, selected)
    # Check the final specialized ABI too, including defaults and inherited
    # implementations. The erased function type alone cannot distinguish
    # receiver modes or concrete layouts.
    signatures = {}
    for target, (i, ty, mutable, signature) in selected.items():
        fn = ir.functions[target]
        actual = [(p.attrs["type"], p.attrs["mutable"], bool(p.attrs.get("readonly")))
                  for p in fn.attrs["params"]]
        expected = [(ty, mutable, not mutable), *((t, False, False) for t in signature.args[1:])]
        if (actual != expected or fn.attrs["return"] != signature.elem or fn.attrs["using"]
                or signatures.setdefault(i, signature) != signature):
            raise ValueError("specialized dispatch signature mismatch")
    routes, thunks, temporaries = {}, {}, {}
    for fn in list(ir.functions.values()):
        for call in Lowerer._source_nodes(fn):
            if call.kind != "call" or call.attrs.get("callee") not in selected:
                continue
            target = call.attrs["callee"]
            i, ty, mutable, signature = selected[target]
            receiver = call.children[1]
            if mutable:
                if receiver.kind != "prefix" or receiver.value != "mut":
                    raise ValueError("expected mutable receiver loan")
                receiver = receiver.children[0]
            if receiver.attrs.get("resolved") != ty or call.attrs["resolved"] != signature.elem:
                raise ValueError("wrong receiver or result type")
            if i not in routes:
                routes[i] = _route(ir, i, call.token, signature)
            if target not in thunks:
                thunks[target] = _thunk(ir, i, target, ty, mutable, signature)
            if not mutable and not addressable(receiver):
                # The wrapper owns the temporary. A reference must retain the
                # caller's checked place, never point into the wrapper frame.
                if borrowed_type(signature.elem):
                    raise ValueError("borrowed dispatch reference result requires an addressable receiver")
                if target not in temporaries:
                    temporaries[target] = _temporary(ir, i, call.token, ty, signature, routes[i], thunks[target])
                call.children[0].value = call.attrs["callee"] = temporaries[target]
            else:
                _dispatch(call, routes[i], thunks[target], signature, ty, mutable)
    verify_ir(ir)
