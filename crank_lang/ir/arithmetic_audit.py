"""Replay omitted integer checks without using the emitters' range or proof helpers."""
from operator import add, ge, gt, le, lt, mul, sub

from crank_lang.frontend.frontend import expression_children
from crank_lang.integer_types import INTEGER_TYPES
from crank_lang.ir.pass_verify import failure


_OP = {"+": add, "-": sub, "*": mul}
_RELATION = {"<": lt, "<=": le, ">": gt, ">=": ge}


def _literal(node):
    neg = node.kind == "prefix" and node.value == "-"
    leaf = node.children[0] if neg else node
    if leaf.kind == "literal" and type(leaf.value) is int:
        return -leaf.value if neg else leaf.value


def _result(node, names):
    op = _OP[node.value]
    a, b = (_interval(child, names) for child in node.children)
    corners = [op(x, y) for x in a for y in b]
    return min(corners), max(corners)


def _interval(node, names):
    ty = INTEGER_TYPES[node.attrs["resolved"].name]
    lo, hi = ty.low, ty.high
    value = _literal(node)
    if value is not None:
        return value, value
    if node.kind == "name":
        return names.get(id(node), (lo, hi))
    if node.kind == "cast":
        if "target_pointer_words" in node.attrs:
            size = 4 * node.attrs["target_pointer_words"]
            return size, size
        if node.children[0].attrs["resolved"].name in INTEGER_TYPES:
            a, b = _interval(node.children[0], names)
            return max(lo, a), min(hi, b)
    if node.kind == "binary" and node.value in _OP:
        # A completed subexpression fits its type. If its own check was
        # omitted, that decision is verified separately at its emission.
        a, b = _result(node, names)
        return max(lo, a), min(hi, b)
    if node.kind == "binary" and node.value == "&":
        for child in node.children:
            a, b = _interval(child, names)
            if a >= 0:
                lo, hi = 0, min(hi, b)
    return lo, hi


def _narrow(guard, facts, truth):
    if guard.kind != "binary":
        return
    if not truth and guard.value == "or":
        for child in guard.children:
            _narrow(child, facts, False)
        return
    lhs, rhs = guard.children
    key, c = lhs.attrs.get("binding"), _literal(rhs)
    if lhs.kind != "name" or key not in facts or c is None:
        return
    op = guard.value if truth else {"<": ">=", ">": "<="}.get(guard.value)
    lo, hi = facts[key]
    if op in ("<", "<="):
        facts[key] = lo, min(hi, c - int(op == "<"))
    elif op in (">", ">="):
        facts[key] = max(lo, c + int(op == ">")), hi


def immutable_ranges(fn):
    """Derive intervals at each name use from concrete bindings, never Wasm slots."""
    names = {}

    def visit(body, facts):
        for node in body:
            if node.kind == "name" and node.attrs.get("binding") in facts:
                names[id(node)] = facts[node.attrs["binding"]]
            visit(expression_children(node), dict(facts))
            if node.kind == "bind" and not node.attrs.get("mutable") and not node.attrs.get("borrow_alias"):
                if node.attrs["resolved"].name in INTEGER_TYPES:
                    facts[node.attrs["binding"]] = _interval(node.children[0], names)
            nested = node.attrs.get("body", ())
            inner = dict(facts)
            if node.kind == "if":
                _narrow(node.children[0], inner, True)
            visit(nested, inner)
            for key in ("else", "arms"):
                visit(node.attrs.get(key, ()), dict(facts))
            if node.kind == "if" and nested and nested[-1].kind == "return" and not node.attrs.get("else"):
                _narrow(node.children[0], facts, False)

    params = {}
    for p in fn.attrs["params"]:
        ty = INTEGER_TYPES.get(p.attrs["type"].name)
        if ty and not p.attrs.get("mutable") and not p.attrs.get("readonly"):
            params[p.attrs["binding"]] = ty.low, ty.high
    visit(fn.children, params)
    return names


def divisor(function, node, *, floor_rem=False):
    value = _literal(node)
    if value is not None and value != 0 and (value != -1 or floor_rem):
        return
    if node.kind == "binary" and node.value == "|":
        sides = [_interval(child, {}) for child in node.children]
        if all(lo >= 0 for lo, _ in sides) and any(lo > 0 for lo, _ in sides):
            return
    failure("integer arithmetic validation", function, node, "unproved divisor or signed minimum overflow")


def operator(function, node, names=None):
    if node.value in ("/", "%"):
        divisor(function, node.children[1])
        return
    ty = INTEGER_TYPES.get(node.attrs["resolved"].name)
    if ty is None:
        failure("integer arithmetic validation", function, node, "missing integer type")
    if node.value in _OP:
        low, high = _result(node, names or {})
        if ty.low <= low and high <= ty.high:
            return
    elif node.value in ("<<", ">>"):
        left, right = node.children
        a, b = _interval(right, {})
        if 0 <= a <= b < ty.bits:
            lo, hi = _interval(left, {})
            if node.value == ">>" or (lo >= 0 and hi << b <= ty.high):
                return
    failure("integer arithmetic validation", function, node, "unproved overflow or shift check omission")



def compared_sum(function, node, total, strict, negated):
    """Replay `x + K < y` or `x + K <= y`, or its negation, claimed for a comparison, on the three orders of sum and y."""
    left, right = node.children
    limit = right if total is left else left
    ty = total.attrs.get("resolved")
    integer = INTEGER_TYPES.get(getattr(ty, "name", None))
    offsets = [_literal(child) for child in total.children]
    place = limit
    while place.kind == "member" and len(place.children) == 1:
        place = place.children[0]
    written = _RELATION.get(node.value)
    if (written is not None and any(total is side for side in node.children) and total.kind == "binary" and total.value == "+"
            and integer is not None and not integer.signed and integer.bits >= 32 and limit.attrs.get("resolved") == ty
            and any(value is not None and 0 < value <= integer.high for value in offsets)
            and place.kind in ("name", "literal")
            and all((written(a, b) if total is left else written(b, a)) is ((a < b if strict else a <= b) is not negated)
                    for a, b in ((0, 1), (1, 1), (1, 0)))):
        return
    failure("integer arithmetic validation", function, node, "a sum tested through its comparison has another form or relation")
