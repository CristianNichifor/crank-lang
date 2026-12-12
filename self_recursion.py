"""E712: a function that calls itself on every path, so no call of it returns.

Clang finds these under -Winfinite-recursion, for native code only and in terms
of the emitted C. This is the same rule on the specialised source tree, so every
backend rejects the program at the source position. It answers "every path" only
when it is sure: a path that may return, propagate an error, fail an assertion or
loop forever before the call keeps the function legal. Mutual recursion is not
followed.
"""
from frontend import Fault

# What evaluating an expression does first: call the function again, or possibly
# leave it (an error propagated by try, a failed assertion).
CALLS, LEAVES = "calls", "leaves"
# How a statement list can end on a path that has not called the function.
NEXT, EXIT, BREAK, CONTINUE = "next", "exit", "break", "continue"

_STRICT = frozenset({"call", "binary", "prefix", "cast", "member", "index", "slice", "array", "record",
                     "variant", "deref", "bind", "assign", "destructure", "expr", "return"})


def _evaluate(node, name):
    operands = [*node.children, *node.attrs.get("fields", {}).values()]
    found = [_evaluate(operand, name) for operand in operands]
    if node.kind == "binary" and node.value in {"and", "or", "catch"}:
        # Only the left operand always runs.
        if found[0] is not None: return found[0]
        return LEAVES if LEAVES in found else None
    if LEAVES in found: return LEAVES
    if CALLS in found and node.kind in _STRICT: return CALLS
    if node.kind == "prefix" and node.value == "try": return LEAVES
    if node.kind == "call":
        if node.attrs.get("callee") == name: return CALLS
        if node.children[0].value in {"assert", "assert_eq"}: return LEAVES
    return None


def _loop(node, name):
    ends = _block(node.attrs["body"], name)
    forever = node.kind == "while" and node.children[0].kind == "literal" and node.children[0].value is True
    if not forever: return {NEXT} | (ends & {EXIT})
    # An endless iteration that never calls the function is a path of its own.
    return ({NEXT} if BREAK in ends else set()) | ({EXIT} if ends - {BREAK} else set())


def _statement(node, name):
    kind, attrs = node.kind, node.attrs
    if kind == "defer": return {NEXT}
    if kind in {"break", "continue"}:
        # A labelled jump may leave any enclosing loop.
        return {EXIT} if node.value is not None else {BREAK if kind == "break" else CONTINUE}
    first = [_evaluate(child, name) for child in node.children]
    if LEAVES not in first and CALLS in first: return set()
    ends = {EXIT} if LEAVES in first else set()
    if kind == "return": return {EXIT}
    if kind in {"while", "for"}: return ends | _loop(node, name)
    if kind == "if":
        ends |= _block(attrs["body"], name)
        return ends if attrs.get("literal_match") else ends | _block(attrs["else"], name)
    if kind == "match":
        for arm in attrs["arms"]: ends |= _block(arm.children, name)
        return ends | _block(attrs["else"], name) if attrs.get("wildcard") else ends
    if kind in {"unsafe", "with"}: return ends | _block(attrs["body"], name)
    return ends | {NEXT}


def _block(body, name):
    ends = set()
    for node in body:
        reached = _statement(node, name)
        ends |= reached - {NEXT}
        if NEXT not in reached: return ends
    return ends | {NEXT}


def endless_recursion(functions):
    """The fault for the first of the functions, each known to call itself, that does so on every path, or None."""
    for fn in functions:
        if fn.children and not _block(fn.children, fn.value):
            return Fault("E712", "Every path through this function calls it again, so no call returns", fn.token,
                         "Return before the recursive call on some path.")
    return None
