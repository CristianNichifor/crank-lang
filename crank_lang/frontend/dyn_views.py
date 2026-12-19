"""Call-scoped, immutable trait views. Only explicit call arguments create loans."""
from crank_lang.frontend.frontend import Node, Ty, VOID, _PLAIN_SCALARS
from crank_lang.frontend.traits import _borrowed_view_methods, source_name
from crank_lang.frontend._borrowed_dispatch import _Layouts, _ordered_methods, _validate_target


def declare(checker):
    from crank_lang.frontend import dyn_lowering
    checker.dyn_layouts = _Layouts(checker)
    for fn in list(checker.functions.values()):
        if not fn.attrs.get("dyn_params"): continue
        if fn.attrs.get("trait_impl") or any(p.attrs["comptime"] for p in fn.attrs["params"]):
            checker.fail("E228", "Borrowed trait views require a non-generic ordinary function", fn)
        for p in fn.attrs["params"]:
            trait = p.attrs.get("dyn_trait")
            if not trait: continue
            view = Ty("dyn$" + trait)
            p.attrs["type"] = view
            if view.name in checker.dyn_views: continue
            if view.name in checker.records and checker.records[view.name].attrs.get("dyn_methods"):
                checker.dyn_views[view.name] = checker.records[view.name].attrs["dyn_methods"]
                continue
            if trait not in checker.trait_supers:
                checker.fail("E220", f"Unknown trait {source_name(trait)}", p)
            slots = _borrowed_view_methods(checker, trait, mutable=True)
            if not slots:
                checker.fail("E228", "A borrowed trait view requires object-safe methods", p)
            for tag in slots:
                method = checker.trait_dispatch[tag]
                _, receiver, *params = method.attrs["params"]
                if (not receiver.attrs.get("readonly") or method.attrs["using"] or method.attrs.get("mut_return")
                        or method.attrs["return"] != VOID and method.attrs["return"].name not in _PLAIN_SCALARS
                        or any(a.attrs.get("readonly") or a.attrs["mutable"] or a.attrs["type"].name not in _PLAIN_SCALARS
                               for a in params)):
                    checker.fail("E228", "A borrowed trait view requires a shared method with scalar arguments and scalar or void result", p)
            checker.dyn_views[view.name] = _ordered_methods(checker, trait, slots)
            if view.name not in checker.records:
                dyn_lowering.declare(checker, view)


def argument(checker, param, arg, args):
    from crank_lang.frontend import dyn_lowering
    trait, view = param.attrs["dyn_trait"], param.attrs["type"]
    if arg.kind == "name":
        if checker.lookup(arg.value, arg).ty != view:
            checker.fail("E228", "A concrete value needs an explicit dyn(Trait, ref value) borrow", arg)
        arg.attrs["dyn_argument"] = True
        return
    if arg.attrs.get("dyn_made"): return
    if (arg.kind != "call" or len(arg.children) != 3 or arg.children[0].kind != "name"
            or arg.children[0].value != "dyn" or arg.children[1].kind != "name" or arg.children[1].value != trait):
        checker.fail("E228", f"Expected dyn({source_name(trait)}, ref value)", arg)
    loan = arg.children[2]
    if loan.kind != "prefix" or loan.value != "ref" or loan.children[0].kind != "name":
        checker.fail("E171", "A borrowed trait argument requires ref of a named record", loan)
    if any(a is not arg and a.kind not in {"literal", "name"} for a in args):
        checker.fail("E171", "Bind other arguments before borrowing a trait receiver", arg)
    place = loan.children[0]
    concrete = checker.lookup(place.value, place).ty
    record = checker.records.get(concrete.name)
    if not record or record.kind != "type" or not checker.plain_value(concrete):
        checker.fail("E228", "A borrowed trait argument requires a plain record", place)
    try:
        table = checker.dyn_layouts.table(trait, concrete)
        for slot in table.slots:
            _validate_target(table, slot)
    except ValueError as exc:
        checker.fail("E223", f"Cannot borrow {concrete} as {source_name(trait)}: {exc}", arg)
    if any(slot.bindings for slot in table.slots):
        checker.fail("E228", "A borrowed trait view needs a concrete method implementation", arg)
    maker = dyn_lowering.maker(checker, view, table, arg.token)
    arg.children = [Node("name", arg.token, maker), place]
    arg.attrs["dyn_made"] = True


def receiver_call(checker, call, value, tag):
    from crank_lang.frontend import dyn_lowering
    binding = next((scope[value.value] for scope in reversed(checker.scopes) if value.value in scope), None)
    if not binding or binding.ty.name not in checker.dyn_views: return False
    if tag not in checker.dyn_views[binding.ty.name] or value is not call.children[1]:
        checker.fail("E228", "This method is not available on the borrowed trait view", call)
    name = dyn_lowering.caller(checker, binding.ty, tag, call.token)
    value.attrs["dyn_argument"] = True
    call.children[0] = Node("name", call.token, name)
    return True
