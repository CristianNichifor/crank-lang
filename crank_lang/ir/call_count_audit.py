"""Validate wrapping additions against the return grammar of the concrete IR."""
from crank_lang.frontend.frontend import Ty
from crank_lang.ir.pass_verify import failure, nodes


def _check(fn, functions, selected):
    result = fn.attrs["return"]
    if result not in (Ty("i64"), Ty("u64"), Ty("usize")):
        return False

    # Each invocation contributes at most one unit in addition to the results
    # of completed self-calls. Flatten each return separately, stopping at
    # call boundaries so arithmetic in recursive arguments never qualifies.
    for stmt in nodes(fn.children):
        if stmt.kind == "fn":
            return False
        if stmt.kind != "return":
            continue
        if len(stmt.children) != 1:
            return False
        credit = 1
        pending = list(stmt.children)
        while pending:
            term = pending.pop()
            if term.attrs.get("resolved") != result:
                return False
            if term.kind == "literal" and type(term.value) is int and 0 <= term.value <= credit:
                credit -= term.value
            elif term.kind == "binary" and term.value == "+" and len(term.children) == 2:
                selected.discard(id(term))
                pending.extend(term.children)
            elif term.kind == "call" and term.children:
                target = term.children[0]
                if (target.kind not in {"name", "member"} or "indirect" in term.attrs
                        or "enum_constructor" in term.attrs or functions.get(target.value) is not fn):
                    return False
            else:
                return False
    return not selected


def verify(functions, decisions, owner=None):
    """Check all claimed sites, including the original bodies of inlined calls."""
    outstanding = set(decisions)
    for fn in functions.values() if owner is None else (owner,):
        sites = {id(n): n for n in nodes(fn.children) if id(n) in outstanding}
        if not sites:
            continue
        if not _check(fn, functions, set(sites)):
            failure("call-count addition", fn.value, next(iter(sites.values())),
                    "unchecked sum does not count completed calls")
        outstanding.difference_update(sites)
    if outstanding:
        failure("call-count addition", "<module>", None, "unknown unchecked sum")
