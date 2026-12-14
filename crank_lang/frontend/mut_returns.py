"""Mutable-alias returns: `fn f(c: mut C, ...) -> mut T { return mut PLACE }`.

Such a function is a place projection rooted at its one `mut` parameter. The
checker expands each call, `let x = mut f(mut c, i)`, to PLACE with the
parameters substituted, so the result is an ordinary `let x = mut PLACE`
alias: its root stays exclusively borrowed for the alias's scope, and no
backend sees a function that returns a pointer.
"""
import copy

from crank_lang.frontend.frontend import Ty

PLACE_KINDS = {"name", "member", "index", "literal", "binary"}


def place_function(checker, fn):
    """Check the shape of a mutable-alias function; return its place and mut parameter."""
    params = fn.attrs["params"]
    borrowed = [p for p in params if p.attrs.get("mutable")]
    if len(borrowed) != 1:
        checker.fail("E393", f"{fn.value} returns mut and needs exactly one mut parameter to borrow from", fn)
    # Compile-time type parameters are allowed: a generic impl method (Map(V))
    # is a place over its value parameters, and expansion binds the types.
    if any(p.attrs.get("comptime") and p.attrs["type"] != Ty("Type") for p in params) or fn.attrs.get("using"):
        checker.fail("E394", "A mutable-alias return takes only comptime type parameters and no using", fn)
    body = fn.children
    if (len(body) != 1 or body[0].kind != "return" or not body[0].children
            or body[0].children[0].kind != "prefix" or body[0].children[0].value != "mut"):
        checker.fail("E394", f"{fn.value} returns mut, so its body is one return mut PLACE", fn)
    place = body[0].children[0].children[0]
    base = place
    while base.kind in {"member", "index"}: base = base.children[0]
    if base.kind != "name" or base.value != borrowed[0].value:
        checker.fail("E393", f"The returned place must be rooted at the mut parameter {borrowed[0].value}", place)
    names = {p.value for p in params if not p.attrs.get("comptime")}
    pending = [place]
    while pending:
        node = pending.pop()
        if node.kind not in PLACE_KINDS or (node.kind == "name" and node.value not in names):
            checker.fail("E394", "A returned place reads only its parameters, fields, elements and literals", node)
        pending.extend(node.children)
    return fn, place, borrowed[0]


def expand(checker, bind, init):
    """Replace `mut f(mut c, i)` in a let binding with f's place over c and i.

    A generic f is expanded at its instance: its type parameters are bound by
    unifying the borrowed parameter's type with the argument's, and every
    other parameter and the result are checked at the bound types.
    """
    call = init.children[0]
    fn, place, borrowed = checker.place_functions[call.children[0].value]
    params, args = fn.attrs["params"], call.children[1:]
    if len(args) != len(params):
        checker.fail("E108", f"{fn.value} expects {len(params)} arguments", call)
    generics = {p.value for p in params if p.attrs.get("comptime")}
    mapping, bindings = {}, {}
    for param, arg in zip(params, args):
        if param is borrowed:
            if arg.kind != "prefix" or arg.value != "mut":
                checker.fail("E111", f"Pass {param.value} as mut: the result borrows it", arg)
            mapping[param.value] = arg.children[0]
    root = mapping[borrowed.value]
    actual = checker.expr(root, projection_base=True)
    expected = borrowed.attrs["type"]
    if generics:
        from crank_lang.frontend.traits import _application, show, unify
        if unify(expected, _application(checker, actual), generics, bindings) is None:
            checker.fail("E103", f"{fn.value} borrows {expected}, not {actual}", root)
        expected = checker.substitute(expected, bindings)
        from crank_lang.frontend.frontend import type_operand
        for param, arg in zip(params, args):
            # An explicit type argument must name the type the borrowed place has.
            if param.value in generics and checker.substitute(type_operand(arg), {}) != bindings.get(param.value):
                checker.fail("E103", f"Type argument {param.value} does not match the borrowed {show(checker, actual)}", arg)
    checker.expect_type(expected, actual, root)
    for param, arg in zip(params, args):
        if param is borrowed or param.value in generics: continue
        if arg.kind not in {"name", "literal"}:
            checker.fail("E396", "Arguments beside the borrowed one are names or literals", arg,
                         "Bind the value with let first.")
        want = checker.substitute(param.attrs["type"], bindings) if bindings else param.attrs["type"]
        checker.expect_data(want, arg)
        checker.expect_type(want, checker.expr(arg), arg)
        mapping[param.value] = arg
    owner = fn.attrs.get("module_id", 0)

    def substitute(node):
        if node.kind == "name": return copy.deepcopy(mapping[node.value])
        clone = copy.copy(node)
        clone.attrs = dict(node.attrs)
        # Fields the place names were written in f's module, which may read
        # its own private fields; the caller still cannot spell them.
        if node.kind == "member": clone.attrs["place_module"] = owner
        clone.children = [substitute(child) for child in node.children]
        return clone
    init.children[0] = substitute(place)
    init.children[0].attrs["place_call"] = call.token  # where a refused borrow is reported: the place has f's tokens
    result = fn.attrs["return"]
    return checker.substitute(result, bindings) if bindings else result
