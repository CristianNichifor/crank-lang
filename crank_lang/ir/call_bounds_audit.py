"""Replay a callee's return paths before trusting its result as an index."""

from crank_lang.ir import bounds_audit, bounds_facts, guard_validation, pass_verify


def _below(value, view, views, facts):
    # A checked subtraction traps on underflow. Any successful result
    # of len - positive is strictly below this parameter's length.
    if value.kind == "binary" and value.value == "-":
        length, count = value.children
        if (length.kind == "member" and length.value == "len" and length.children[0].kind == "name"
                and length.children[0].attrs.get("binding") == view and count.kind == "literal"
                and type(count.value) is int and count.value > 0):
            return True
    proposal = (value, 0)
    if value.kind == "binary" and value.value in {"+", "-"}:
        left, right = value.children
        if right.kind != "literal" or type(right.value) is not int:
            return False
        proposal = (left, right.value if value.value == "+" else -right.value)
    return any(guard_validation.valid_element(facts, view, shorter, value, proposal) for shorter in views)


def _all_returns(fn, view, views, addresses, target, forward_ir):
    """Propagate facts along live paths, intersecting only fall-through edges."""
    def written(node, key):
        return bounds_facts.may_write_index(node, key, addresses)

    def forwarded(value, scopes):
        if forward_ir is None:
            return False
        # Independently find a dominating initializer along this path.
        # Never ask the optimizer for the binding's origin or a cached proof.
        if value.kind == "name":
            key = value.attrs.get("binding")
            if key is None or key in addresses:
                return False
            for body, stop in scopes:
                for pos in range(stop - 1, -1, -1):
                    step = body[pos]
                    if step.kind == "bind" and step.attrs.get("binding") == key:
                        return (not step.attrs.get("mutable") and not step.attrs.get("borrow_alias")
                                and bool(step.children)
                                and _justified(forward_ir, view, step.children[0], target, forward=False))
            return False
        return _justified(forward_ir, view, value, target, forward=False)

    def walk(body, facts, parents):
        for pos, step in enumerate(body):
            if step.kind == "return":
                if not step.children:
                    return False, None
                value = step.children[0]
                return _below(value, view, views, facts) or forwarded(value, ((body, pos), *parents)), None
            kept = frozenset(f for f in facts if not bounds_facts.fact_written(f, step, written))
            bounds_audit.retained(fn.value, (step,), kept, target=target)
            if step.kind == "if" and not step.attrs.get("match_scope"):
                condition = step.children[0]
                paths = []
                for holds, branch in ((True, "body"), (False, "else")):
                    extra = bounds_facts.bound_facts(condition, views, {}, holds=holds)
                    if not holds:
                        extra = extra | bounds_facts.refuted_indexes(condition, step, views)
                    direct = guard_validation.direct_length_bound(condition, holds)
                    if direct is not None:
                        bounds_audit._check_direct_guard(fn.value, condition, extra, direct, target=target)
                    bounds_audit.retained(fn.value, (condition,), extra, target=target)
                    valid, out = walk(step.attrs.get(branch) or (), kept | extra, ((body, pos), *parents))
                    if not valid:
                        return False, None
                    if out is not None:
                        paths.append(out)
                if not paths:
                    return True, None
                facts = frozenset.intersection(*paths)
            else:
                if any(node.kind == "return" for node in pass_verify.nodes([step])):
                    return False, None
                kept |= bounds_facts.stepped_facts(step, facts, addresses)
                facts = bounds_facts.facts_after_statement(step, kept, views, {}, written)
                bounds_audit.learned(fn.value, step, kept, facts, target=target)
                length = bounds_facts.length_fact(step, views)
                if length is not None and length[1] not in addresses:
                    bounds_audit.assigned(fn.value, step, kept, views, (length,), target=target)
                    facts |= {length}
        return True, facts

    valid, remaining = walk(fn.children, frozenset(), ())
    return valid and remaining is None


def _justified(ir, view, call, target, *, forward=True):
    from crank_lang.semantics.place_addresses import address_taken_bindings

    if (view is None or call.kind != "call" or "indirect" in call.attrs or not call.children
            or call.children[0].kind != "name" or "binding" in call.children[0].attrs):
        return False
    name, arguments = ir.call_parts(call)
    fn = ir.functions.get(name)
    if fn is None or name in ir.imported or fn.attrs["return"].name != "usize":
        return False
    addresses = address_taken_bindings(fn, ir)
    views = frozenset(p.attrs["binding"] for p in fn.attrs["params"] if p.attrs["type"].name == "slice"
                      and not p.attrs.get("mutable") and not p.attrs.get("readonly")
                      and p.attrs["binding"] not in addresses)
    for param, arg in zip(fn.attrs["params"], arguments):
        binding = param.attrs["binding"]
        if (binding in views and arg.kind == "name" and arg.attrs.get("binding") == view
                and _all_returns(fn, binding, views, addresses, target, ir if forward else None)):
            return True
    return False


def index(function, ir, view, call, *, target=None):
    if not _justified(ir, view, call, target):
        pass_verify.failure("bounds call validation", function, call,
                            "unchecked index lacks a bound on every return for this argument", target=target)


def bound(function, ir, statement, stable_views, facts, *, target=None):
    for fact in sorted(facts, key=repr):
        if (statement.kind != "bind" or statement.attrs.get("borrow_alias") or not statement.children
                or len(fact) != 3 or fact[0] not in stable_views or fact[1] != statement.attrs.get("binding")
                or fact[2] != 0 or not _justified(ir, fact[0], statement.children[0], target)):
            pass_verify.failure("bounds call validation", function, statement,
                                "call-result fact has no matching return proof", target=target)
