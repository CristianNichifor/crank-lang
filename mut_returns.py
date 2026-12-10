"""Mutable-alias returns: `fn f(c: mut C, ...) -> mut T { return mut PLACE }`.

Such a function is a place projection rooted at its one `mut` parameter. The
checker expands each call, `let x = mut f(mut c, i)`, to PLACE with the
parameters substituted, so the result is an ordinary `let x = mut PLACE`
alias: its root stays exclusively borrowed for the alias's scope, and no
backend sees a function that returns a pointer.
"""
import copy

PLACE_KINDS = {"name", "member", "index", "literal", "binary"}


def place_function(checker, fn):
    """Check the shape of a mutable-alias function; return its place and mut parameter."""
    params = fn.attrs["params"]
    borrowed = [p for p in params if p.attrs.get("mutable")]
    if len(borrowed) != 1:
        checker.fail("E393", f"{fn.value} returns mut and needs exactly one mut parameter to borrow from", fn)
    if any(p.attrs.get("comptime") for p in params) or fn.attrs.get("bounds") or fn.attrs.get("using"):
        checker.fail("E394", "A mutable-alias return takes no comptime parameters, bounds or using", fn)
    body = fn.children
    if (len(body) != 1 or body[0].kind != "return" or not body[0].children
            or body[0].children[0].kind != "prefix" or body[0].children[0].value != "mut"):
        checker.fail("E394", f"{fn.value} returns mut, so its body is one return mut PLACE", fn)
    place = body[0].children[0].children[0]
    base = place
    while base.kind in {"member", "index"}: base = base.children[0]
    if base.kind != "name" or base.value != borrowed[0].value:
        checker.fail("E393", f"The returned place must be rooted at the mut parameter {borrowed[0].value}", place)
    names = {p.value for p in params}
    pending = [place]
    while pending:
        node = pending.pop()
        if node.kind not in PLACE_KINDS or (node.kind == "name" and node.value not in names):
            checker.fail("E394", "A returned place reads only its parameters, fields, elements and literals", node)
        pending.extend(node.children)
    return fn, place, borrowed[0]


def expand(checker, bind, init):
    """Replace `mut f(mut c, i)` in a let binding with f's place over c and i."""
    call = init.children[0]
    fn, place, borrowed = checker.place_functions[call.children[0].value]
    params, args = fn.attrs["params"], call.children[1:]
    if len(args) != len(params):
        checker.fail("E108", f"{fn.value} expects {len(params)} arguments", call)
    mapping = {}
    for param, arg in zip(params, args):
        if param is borrowed:
            if arg.kind != "prefix" or arg.value != "mut":
                checker.fail("E111", f"Pass {param.value} as mut: the result borrows it", arg)
            mapping[param.value] = arg.children[0]
            continue
        if arg.kind not in {"name", "literal"}:
            checker.fail("E396", "Arguments beside the borrowed one are names or literals", arg,
                         "Bind the value with let first.")
        checker.expect_type(param.attrs["type"], checker.expr(arg), arg)
        mapping[param.value] = arg

    def substitute(node):
        if node.kind == "name": return copy.deepcopy(mapping[node.value])
        clone = copy.copy(node)
        clone.attrs = dict(node.attrs)
        clone.children = [substitute(child) for child in node.children]
        return clone
    root = mapping[borrowed.value]
    checker.expect_type(borrowed.attrs["type"], checker.expr(root, projection_base=True), root)
    init.children[0] = substitute(place)
    return fn.attrs["return"]
