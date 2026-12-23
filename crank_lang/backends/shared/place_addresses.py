"""Which named places of a lowered function have their address taken.

Both the C emitter and the Direct Wasm emitter ask these questions of the same
typed IR, and the bounds facts rest on the answers. They live apart from the
Direct Wasm emitter so a native build does not load a Wasm code generator to
walk a function body.
"""
from crank_lang.frontend.frontend import VOID
from crank_lang.semantics.liveness import expression_children


def address_taken_bindings(fn, ir, persistent=False):
    """Find named places whose address is requested anywhere in this function.

    With `persistent`, a place lent with `mut` straight to a call is left out:
    the callee cannot keep the address, and the lend itself counts as a write
    to the index facts (bounds_facts.may_write_wide). A ptr.of root is always
    taken: the pointer outlives the call, so it also blocks index facts."""
    taken = set()
    # Only the persistent query needs to distinguish an immediate call parent.
    pending = [(child, None) for child in fn.children] if persistent else list(fn.children)
    while pending:
        if persistent:
            node, parent = pending.pop()
        else:
            node = pending.pop()
        if node.kind == "prefix" and node.value in {"mut", "move", "ref"}:
            target = node.children[0]
            lent = persistent and node.value == "mut" and parent is not None and parent.kind == "call"
            if target.kind == "name" and "binding" in target.attrs and not lent:
                taken.add(target.attrs["binding"])
        if node.kind == "cast" and "raw_source" in node.attrs:
            # ptr.of / ptr.of_mut: the place's root lives in the frame.
            root = node.children[0]
            while root.kind in {"member", "index"}: root = root.children[0]
            if root.kind == "name" and "binding" in root.attrs:
                taken.add(root.attrs["binding"])
        if node.kind == "call":
            callee, args = ir.call_parts(node)
            function = ir.functions.get(callee)
            if function is not None:
                for parameter, argument in zip(function.attrs['params'], args):
                    if parameter.attrs.get('readonly') and argument.kind == 'name' and 'binding' in argument.attrs:
                        taken.add(argument.attrs['binding'])
        if persistent:
            pending.extend((child, node) for child in expression_children(node))
            pending.extend((child, node) for child in node.attrs.get("body", ()))
            pending.extend((child, node) for child in node.attrs.get("else", ()))
        else:
            pending.extend(expression_children(node))
            pending.extend(node.attrs.get("body", ()))
            pending.extend(node.attrs.get("else", ()))
    return taken


def stable_view_bindings(fn, address_taken):
    """Find immutable slice bindings whose descriptor storage never changes.

    A slice descriptor is only rewritten by assignment to its own binding or
    through its address. Local views are always let-bound and immutable
    parameters cannot be reassigned, so without an address-taking use the
    descriptor bytes stay fixed while the binding is in scope. A snapshot of
    such a descriptor is indistinguishable from the original (backing data is
    shared either way), so reads may use the binding storage directly.
    """
    stable = {}
    for parameter in fn.attrs["params"]:
        if (parameter.attrs["type"].name == "slice" and not parameter.attrs["mutable"]
                and not parameter.attrs.get("readonly") and parameter.attrs["binding"] not in address_taken):
            stable[parameter.attrs["binding"]] = parameter.attrs["type"]
    pending = list(fn.children)
    while pending:
        node = pending.pop()
        if (node.kind == "bind" and node.attrs.get("resolved", VOID).name == "slice"
                and not node.attrs["mutable"] and not node.attrs.get("borrow_alias")
                and "binding" in node.attrs and node.attrs["binding"] not in address_taken):
            stable[node.attrs["binding"]] = node.attrs["resolved"]
        pending.extend(expression_children(node))
        pending.extend(node.attrs.get("body", ()))
        pending.extend(node.attrs.get("else", ()))
    return stable
