"""Shared and exclusive trait loans for calls and immutable local bindings."""
from crank_lang.frontend import dyn_lowering
from crank_lang.frontend.frontend import Node, Ty, VOID, _PLAIN_SCALARS, dyn_loan_result, dyn_slice_argument
from crank_lang.frontend.traits import _borrowed_view_methods, source_name
from crank_lang.frontend._borrowed_dispatch import _Layouts, _ordered_methods, _validate_target, _view_width


class _CheckedLayouts(_Layouts):
    """Slot tables of one checked program, each validated against its declarations.

    A table is immutable and its maker is generated once, so a later borrow
    of the same pair repeats the validation only if a slot's dispatcher or
    target declaration is no longer the one that passed. A failure is never
    remembered: every site reports it.
    """

    def __init__(self, checker):
        super().__init__(checker)
        self._validated = {}

    def validated(self, trait, concrete):
        """The table with every slot target checked. Raises ValueError like table()."""
        key = trait, concrete
        dispatch, functions = self.checker.trait_dispatch, self.checker.functions
        known = self._validated.get(key)
        if known is not None:
            table, witness = known
            for slot, (dispatcher, target) in zip(table.slots, witness):
                if dispatch.get(slot.method) is not dispatcher or functions.get(slot.function) is not target:
                    break
            else:
                return table
            del self._validated[key]
        table = self.table(trait, concrete)
        for slot in table.slots:
            result = dispatch[slot.method].attrs["return"]
            _validate_target(table, slot, allow_records=True, allow_borrowed_result=dyn_loan_result(result))
        self._validated[key] = table, tuple((dispatch[slot.method], functions[slot.function]) for slot in table.slots)
        return table


def declare(checker):
    checker.dyn_layouts = _CheckedLayouts(checker)
    # Only the parser marks a trait parameter, together with dyn_params on its function.
    checker.dyn_inputs = {p.attrs["dyn_trait"] for fn in checker.functions.values() if fn.attrs.get("dyn_params")
                          for p in fn.attrs["params"] if p.attrs.get("dyn_trait") and not p.attrs.get("dyn_mut")}
    for record in [*checker.records.values(), *checker.data.templates.values()]:
        if record.attrs.get("dyn_fields"):
            for field in record.children:
                if field.attrs.get("dyn_trait"):
                    _declare_view(checker, field)
    for fn in list(checker.functions.values()):
        if not fn.attrs.get("dyn_params"): continue
        if fn.attrs.get("trait_impl"):
            checker.fail("E228", "Borrowed trait views require an ordinary function", fn)
        for p in fn.attrs["params"]:
            trait = p.attrs.get("dyn_trait")
            if not trait: continue
            _declare_view(checker, p)
        if fn.attrs.get("dyn_return"):
            if fn.attrs["return"].name.startswith("mutdyn$"):
                _declare_exclusive_result(checker, fn)
                continue
            trait = fn.attrs["dyn_return"]
            _declare_view(checker, Node("result", fn.token, attrs={"dyn_trait": trait}))
            params = fn.attrs["params"]
            if not any(_shared_lender(p, trait) for p in params) or any(
                    not _shared_lender(p, trait) and (p.attrs["mutable"] or p.attrs.get("dyn_trait")
                    or p.attrs["type"].name not in _PLAIN_SCALARS) for p in params):
                checker.fail("E171", "A borrowed trait result requires shared lenders and optional scalar inputs", fn)


def _shared_lender(param, trait):
    return param.attrs.get("readonly") or (
        param.attrs.get("dyn_trait") == trait and not param.attrs.get("dyn_mut"))


def returned(checker, value):
    """Each path must borrow an original parameter binding, even under shadowing."""
    fn = checker.current
    if fn.attrs["return"].name.startswith("mutdyn$"):
        return _return_exclusive(checker, fn, value)
    trait = fn.attrs["dyn_return"]
    if value.kind == "name":
        place = value
        value.attrs["dyn_argument"] = True
    else:
        if value.kind != "call":
            checker.fail("E171", "Return a direct dyn borrow of a shared parameter", value)
        result = Node("result", fn.token, attrs={"dyn_trait": trait, "type": fn.attrs["return"]})
        argument(checker, result, value, [value], [result])
        place, _ = _receiver_place(checker, value.children[1])
    if (place.kind != "name" or not any(p.value == place.value and _shared_lender(p, trait)
            and bool(p.attrs.get("dyn_trait")) == (place is value) for p in fn.attrs["params"])
            or checker.lookup(place.value, place) is not checker.scopes[0][place.value]):
        checker.fail("E713", "A returned trait view must borrow a caller's shared parameter", value)


def _declare_view(checker, p):
    trait = p.attrs["dyn_trait"]
    exclusive = p.attrs.get("dyn_mut", False)
    view = Ty(("mutdyn$" if exclusive else "dyn$") + trait)
    p.attrs["type"] = view
    if view.name in checker.dyn_views: return
    if view.name in checker.records and checker.records[view.name].attrs.get("dyn_methods"):
        checker.dyn_views[view.name] = checker.records[view.name].attrs["dyn_methods"]
        return
    if trait not in checker.trait_supers:
        checker.fail("E220", f"Unknown trait {source_name(trait)}", p)
    slots = _borrowed_view_methods(checker, trait, mutable=True)
    if not slots:
        checker.fail("E228", "A borrowed trait view requires object-safe methods", p)
    for tag in slots:
        method = checker.trait_dispatch[tag]
        _, receiver, *params = method.attrs["params"]
        if receiver.attrs["mutable"] and not exclusive:
            checker.fail("E228", "A mut Self method requires a mut dyn parameter", p)
        payload = method.attrs["return"]
        while payload.name == "error":
            payload = payload.elem
        loan = (not receiver.attrs["mutable"] and (not exclusive or method.attrs["return"].name != "error")
                and dyn_loan_result(method.attrs["return"])
                and not any(dyn_slice_argument(a.attrs["type"]) for a in params))
        widths = [_view_width(checker, a.attrs["type"]) for a in params]
        if (method.attrs["using"] or method.attrs.get("mut_return")
                or payload != VOID and not loan and not checker.function_value_part(payload, nested=True)
                or not all(widths) or any(a.attrs.get("readonly") or a.attrs["mutable"] for a in params)):
            checker.fail("E228", "A borrowed trait view requires a method with scalar, scalar slice or plain record arguments and a scalar, plain record or void result payload", p)
        # The Wasm runner accepts at most 1000 parameters, including the
        # environment and a possible hidden typed-result address.
        if sum(widths) > 998 and (payload.name in checker.records
                                  or any(a.attrs["type"].name not in _PLAIN_SCALARS for a in params)):
            checker.fail("E228", "Borrowed trait method with records exceeds 998 scalar parameters", p)
    checker.dyn_views[view.name] = _ordered_methods(checker, trait, slots)
    if view.name not in checker.records:
        dyn_lowering.declare(checker, view, exclusive)


def local(checker, binding):
    """A scoped trait loan starts at a constructor or a checked shared-result call."""
    if not hasattr(checker, "dyn_layouts"):
        checker.dyn_layouts = _CheckedLayouts(checker)
    _declare_view(checker, binding)
    init = binding.children[0]
    if not binding.attrs.get("dyn_mut") and init.kind in {"name", "member"}:
        # Each immutable descriptor carries the same caller storage. The
        # origins pass keeps it borrowed through the last use of every copy.
        source = checker.lookup(init.value, init).ty if init.kind == "name" else _field_type(checker, init)
        if source != binding.attrs["type"]:
            checker.fail("E171", "Copy only a matching shared trait view or a named record's shared field", init)
        init.attrs["dyn_argument"] = True
        return
    if init.kind != "call":
        mode = "mut" if binding.attrs.get("dyn_mut") else "ref"
        checker.fail("E171", f"Initialize a local trait view directly with dyn(Trait, {mode} value)", init)
    target = checker.functions.get(init.children[0].value) if init.children[0].kind == "name" else None
    if target and target.attrs.get("dyn_return") and target.attrs["return"] == binding.attrs["type"]:
        if binding.attrs.get("dyn_mut"):
            _exclusive_result_call(checker, target, init)
            init.attrs["dyn_local"] = True
            return
        params = target.attrs["params"]
        if len(init.children) - 1 != len(params):
            checker.fail("E171", "Supply every argument of the returning function", init)
        for place, param in zip(init.children[1:], params):
            if not _shared_lender(param, target.attrs["dyn_return"]):
                if not _scalar_argument(place):
                    checker.fail("E171", "Bind scalar arguments before borrowing a trait result", place)
                continue
            if _receiver_place(checker, place)[1] != param.attrs["type"]:
                checker.fail("E171", "A returned trait view requires matching named lenders", place)
    else:
        argument(checker, binding, init, [init], [binding])
    init.attrs["dyn_local"] = True


def _scalar_argument(node):
    # The ordinary call checker enforces the scalar type. Only allow operators
    # that cannot invoke user code (even equality can dispatch to a trait).
    if node.kind in {"literal", "name"}:
        return True
    if node.kind == "prefix" and node.value == "-":
        return _scalar_argument(node.children[0])
    if node.kind == "binary" and node.value in {"+", "-", "*", "/", "%"}:
        return all(_scalar_argument(child) for child in node.children)
    return False


def _exclusive_arguments(checker, arg, args, params):
    # Between creating the erased loan and returning from its consumer, no
    # other argument may hold a place, capture a loan or run another call.
    for sibling, param in zip(args, params):
        if sibling is arg or param.attrs.get("dyn_trait"):
            continue
        ty = param.attrs["type"]
        if not (param.attrs.get("readonly") or param.attrs["mutable"]):
            if ty.name in _PLAIN_SCALARS and _scalar_argument(sibling):
                continue
            if sibling.kind == "name" and ty.name in checker.records and _view_width(checker, ty):
                continue
        checker.fail("E171", "Pass a named plain record or scalar name, literal or arithmetic by value beside a mutable trait view", sibling)


def _shared_argument(arg, param):
    if arg.kind in {"literal", "name"}: return True
    if arg.kind != "closure": return False
    # In a template body the literal has not been expanded yet. Its ref
    # and copy captures will become names, a mut capture an explicit borrow.
    from crank_lang.frontend.closures import is_ref_fn_param
    return is_ref_fn_param(param) and all(c.attrs["mode"] in {"copy", "ref"} for c in arg.attrs["captures"])


def arguments(checker, fn, args):
    """Check sibling syntax before typing or specializing the call.

    A name can become a dereference, a string literal a view() call, and a
    disallowed operator a folded literal. Specialization removes callbacks.
    """
    params = fn.attrs["params"]
    generic = {p.value for p in params if p.attrs["comptime"]}
    if generic:
        if len(args) == len(params):
            args = [a for p, a in zip(params, args) if not p.attrs["comptime"]]
        params = [p for p in params if not p.attrs["comptime"]]
        # An inferred parameter may still be symbolic. For the sibling
        # loan check, use a named actual's concrete type. Ordinary argument
        # checking below still infers and validates the whole substitution.
        if len(args) == len(params) and any(p.attrs.get("dyn_mut") for p in params):
            from dataclasses import replace
            params = [replace(p, attrs={**p.attrs, "type": checker.lookup(a.value, a).ty})
                      if p.attrs["type"].name in generic and a.kind == "name" else p
                      for p, a in zip(params, args)]
    if len(args) != len(params): return  # ordinary arity diagnostic
    # Recognize the same source name before erasure. Origin analysis also
    # compares the backing loans of distinct names after lowering.
    seen = {}
    for param, arg in zip(params, args):
        if not param.attrs.get("dyn_trait"): continue
        place = arg
        if place.kind == "call" and place.children and (place.attrs.get("dyn_made") or place.children[0].value == "dyn"):
            place = place.children[-1]
        if place.kind == "prefix": place = place.children[0]
        if place.kind != "name": continue
        exclusive = param.attrs.get("dyn_mut", False)
        if place.value in seen and (exclusive or seen[place.value]):
            checker.fail("E171", "An exclusive trait argument needs a distinct receiver", place)
        seen[place.value] = exclusive
    for param, arg in zip(params, args):
        if "dyn_trait" in param.attrs:
            argument(checker, param, arg, args, params)


def _receiver_place(checker, place):
    # Only ordinary fields preserve the address of the named lender. Do
    # not evaluate the projection here: the maker call checks visibility,
    # writability and loans once, with the original place intact.
    root, path = place, []
    while root.kind == "member":
        path.append(root.value)
        root = root.children[0]
    if root.kind != "name":
        checker.fail("E171", "A borrowed trait argument requires a named record or field", place)
    concrete = checker.lookup(root.value, root).ty
    for field in reversed(path):
        parent = checker.value_declaration(concrete)
        if not parent or parent.kind != "type" or not checker.plain_value(concrete):
            checker.fail("E171", "A borrowed trait receiver requires a stable record field", place)
        concrete = next((ty for f, ty in checker.value_fields(concrete) if f.value == field), None)
        if not concrete or not checker.value_declaration(concrete):
            checker.fail("E171", "A borrowed trait receiver requires a record field", place)
    return root, concrete


def argument(checker, param, arg, args, params):
    trait, view = param.attrs["dyn_trait"], param.attrs["type"]
    exclusive = param.attrs.get("dyn_mut", False)
    mode = "mut" if exclusive else "ref"
    if arg.attrs.get("dyn_made"): return
    if exclusive and not arg.attrs.get("dyn_forwarded"):
        # Like a constructor, an already forwarded argument passed the
        # syntax check before implicit reads rewrote its siblings.
        _exclusive_arguments(checker, arg, args, params)
        if arg.kind == "prefix" and arg.value == "mut" and _field_type(checker, arg.children[0]) == view:
            field = arg.children[0]
            arg.kind, arg.value, arg.children = "member", field.value, field.children
            arg.attrs["dyn_forwarded"] = True
        if arg.kind == "prefix" and arg.value == "mut" and arg.children[0].kind == "name":
            # Forward the same loan. Consume the explicit mode once, before
            # the ordinary call checker sees the generated by-value record.
            arg.kind, arg.value, arg.children = "name", arg.children[0].value, []
            arg.attrs["dyn_forwarded"] = True
    if not exclusive and arg.kind in {"name", "member"}:
        source = checker.lookup(arg.value, arg).ty if arg.kind == "name" else _field_type(checker, arg)
        if source and source != view and source.name in checker.dyn_views and source.name.startswith("dyn$"):
            from crank_lang.frontend.traits import implied
            if trait in implied(checker, [source.name[4:]]):
                convert = dyn_lowering.upcast(checker, source, view, arg.token)
                child = Node(arg.kind, arg.token, arg.value, arg.children, dict(arg.attrs, dyn_argument=True))
                arg.kind, arg.value = "call", None
                arg.children = [Node("name", arg.token, convert), child]
                arg.attrs = dict(dyn_made=True, dyn_local=True)
                return
    if (not exclusive or arg.attrs.get("dyn_forwarded")) and _field_type(checker, arg) == view:
        arg.attrs["dyn_argument"] = True
        return
    if arg.kind == "name":
        if checker.lookup(arg.value, arg).ty != view:
            checker.fail("E228", f"Expected a matching dyn({source_name(trait)}, {mode} value) borrow", arg)
        if exclusive and not arg.attrs.get("dyn_forwarded"):
            checker.fail("E171", "Forward a mutable trait view with mut", arg)
        arg.attrs["dyn_argument"] = True
        return
    if (arg.kind != "call" or len(arg.children) != 3 or arg.children[0].kind != "name"
            or arg.children[0].value != "dyn" or arg.children[1].kind != "name" or arg.children[1].value != trait):
        checker.fail("E228", f"Expected dyn({source_name(trait)}, {mode} value)", arg)
    loan = arg.children[2]
    if loan.kind != "prefix" or loan.value != mode:
        checker.fail("E171", f"A borrowed trait argument requires {mode} of a named record", loan)
    if not exclusive and any(a is not arg and not p.attrs.get("dyn_trait") and not _shared_argument(a, p) for a, p in zip(args, params)):
        checker.fail("E171", "Bind other arguments before borrowing a trait receiver", arg)
    place = loan.children[0]
    root, concrete = _receiver_place(checker, place)
    # The generated maker consumes the exclusive loan inside a nested call.
    # Reject a direct sibling read here before that boundary hides the place.
    # The ordinary loan checker handles distinct names aliasing the same place.
    if exclusive:
        for sibling in args:
            if sibling.kind == "name" and sibling.value == root.value:
                checker.fail("E171", "Copy the record before borrowing it as a mutable trait view", sibling)
    record = checker.records.get(concrete.name)
    # Distinct types are represented as hidden records until erasure. Their
    # bases need not be records and cannot determine receiver eligibility.
    # A shared maker only takes the address of the original binding. For
    # owners require a complete, stable, view-free record. No ownership
    # passes through an erased argument, result or field projection.
    if (not record or record.kind != "type" or record.attrs.get("distinct")
            or not (checker.plain_value(concrete) or
                    (not exclusive and place.kind == "name" and checker.owns_value(concrete)
                     and checker.buffer_element_kind(concrete) == "owning"
                     and not checker.capability_type(concrete) and not checker.view_value(concrete)))):
        checker.fail("E228", "A trait receiver requires a plain record or a shared named owner without views", place)
    try:
        table = checker.dyn_layouts.validated(trait, concrete)
    except ValueError as exc:
        checker.fail("E223", f"Cannot borrow {concrete} as {source_name(trait)}: {exc}", arg)
    maker = dyn_lowering.maker(checker, view, table, arg.token)
    arg.children = [Node("name", arg.token, maker), loan if exclusive else place]
    arg.attrs["dyn_made"] = True


def _field_type(checker, value):
    if value.kind != "member" or value.children[0].kind != "name":
        return None
    base = value.children[0].value
    binding = next((scope[base] for scope in reversed(checker.scopes) if base in scope), None)
    record = binding and checker.value_declaration(binding.ty)
    if record and record.attrs.get("dyn_fields"):
        return next((f.attrs["type"] for f in record.children if f.value == value.value and f.attrs.get("dyn_trait")), None)


def receiver_call(checker, call, value, tag):
    binding = next((scope[value.value] for scope in reversed(checker.scopes) if value.value in scope), None)
    view = _field_type(checker, value) if value.kind == "member" else binding and binding.ty
    if not view or view.name not in checker.dyn_views: return False
    if tag not in checker.dyn_views[view.name]:
        checker.fail("E228", "This method is not available on the borrowed trait view", call)
    requires_mut = checker.trait_dispatch[tag].attrs["params"][1].attrs["mutable"]
    if requires_mut != (value is not call.children[1]):
        checker.fail("E228", "Use mut exactly for methods with a mut Self receiver", call)
    if checker.records[view.name].attrs.get("dyn_mut"):
        if any(not _scalar_argument(a) for a in call.children[2:]):
            checker.fail("E171", "Bind other arguments before calling through a mutable trait view", call)
    call.children[1] = value
    name = dyn_lowering.caller(checker, view, tag, call.token)
    value.attrs["dyn_argument"] = True
    call.children[0] = Node("name", call.token, name)
    return True


def _declare_exclusive_result(checker, fn):
    trait = fn.attrs["dyn_return"]
    _declare_view(checker, Node("result", fn.token, attrs={"dyn_trait": trait, "dyn_mut": True}))
    _exclusive_parameter(checker, fn)


def _exclusive_parameter(checker, fn):
    trait = fn.attrs["dyn_return"]
    lender = None
    for i, param in enumerate(fn.attrs["params"]):
        if param.attrs["mutable"] or (param.attrs.get("dyn_mut") and param.attrs.get("dyn_trait") == trait):
            if lender is not None:
                checker.fail("E171", "An exclusive trait result requires a unique mutable lender", param)
            lender = i, param
        elif param.attrs.get("readonly") or param.attrs["type"].name not in _PLAIN_SCALARS:
            checker.fail("E171", "Pass only scalar values beside an exclusive result lender", param)
    if lender is None:
        checker.fail("E171", "An exclusive trait result requires one mutable parameter", fn)
    return lender


def _return_exclusive(checker, fn, value):
    _, param = _exclusive_parameter(checker, fn)
    if param.attrs.get("dyn_mut"):
        place = value
        place.attrs["dyn_argument"] = True
    else:
        if value.kind != "call":
            checker.fail("E171", "Return a direct dyn borrow of the mutable parameter", value)
        result = Node("result", fn.token, attrs={"dyn_trait": fn.attrs["dyn_return"],
                                               "dyn_mut": True, "type": fn.attrs["return"]})
        argument(checker, result, value, [value], [result])
        place, _ = _receiver_place(checker, value.children[1].children[0])
    if (place.kind != "name" or place.value != param.value
            or checker.lookup(place.value, place) is not checker.scopes[0][param.value]):
        checker.fail("E713", "An exclusive trait result must borrow the caller's mutable parameter", value)


def _exclusive_result_call(checker, target, init):
    index, param = _exclusive_parameter(checker, target)
    args = init.children[1:]
    if len(args) != len(target.attrs["params"]):
        checker.fail("E171", "Supply every argument of the returning function", init)
    for i, sibling in enumerate(args):
        if i != index and not _scalar_argument(sibling):
            checker.fail("E171", "Bind scalar arguments before borrowing a trait result", sibling)
    arg = args[index]
    if arg and arg.kind == "prefix" and arg.value == "mut":
        place = arg.children[0]
    elif arg and arg.attrs.get("dyn_forwarded"):
        # An earlier syntax pass consumed the explicit mut on a view.
        place = arg
    else:
        checker.fail("E171", "Pass a named mutable lender with mut", init)
    if _receiver_place(checker, place)[1] != param.attrs["type"]:
        checker.fail("E171", "An exclusive trait result requires a named lender of the exact parameter type", place)
