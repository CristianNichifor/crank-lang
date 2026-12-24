"""Sums of a range loop that one test before the loop proves free of overflow.

`for i in a..b { sum += f(i) }` over unsigned integers, where every f(i) lies in
0..=m: the loop runs at most b rounds, so with b <= (max - sum) / m at entry no
round can overflow the sum. The emitter then runs a copy of the loop without that
check, which Clang can unroll; the checked loop still runs whenever the test
fails, so an overflow traps at the same round. sum_audit replays the decision.
"""
from crank_lang.integer_types import INTEGER_TYPES

# A step this close to the whole range of the sum would leave too few rounds
# for the unchecked copy to earn its size.
ROUNDS = 1 << 8


def _row(node):
    ty = node.attrs.get("resolved")
    return None if ty is None or ty.args or ty.elem is not None else INTEGER_TYPES.get(ty.name)


def fixed_end(node):
    """A loop end that a body of plain sums cannot move: a local, a literal or a local's length."""
    if node.kind == "member" and node.value == "len": node = node.children[0]
    return node.kind == "literal" or node.kind == "name" and node.attrs.get("binding") is not None


def _bounds(node, index):
    """Inclusive range of a call-free unsigned expression whose every `+` is exact, else None."""
    row = _row(node)
    if row is None or row.signed: return None
    if node.kind == "literal":
        return (node.value, node.value) if type(node.value) is int and 0 <= node.value <= row.high else None
    if node.kind == "name":
        # Inside the loop the index is below its end.
        return (0, row.high - 1) if node.attrs.get("binding") == index else (0, row.high)
    if node.kind == "index":
        base, at = node.children
        view = base.attrs.get("resolved")
        if base.kind != "name" or view is None or view.name not in {"slice", "array"} or _bounds(at, index) is None: return None
        return 0, row.high
    if node.kind == "cast" and len(node.children) == 1:
        inner = _bounds(node.children[0], index)
        if inner is None: return None
        return inner if inner[1] <= row.high else (0, row.high)
    if node.kind != "binary" or len(node.children) != 2: return None
    a, b = (_bounds(child, index) for child in node.children)
    if a is None or b is None: return None
    if node.value == "%" and node.children[1].kind == "literal" and b[1] > 0: return 0, min(a[1], b[1] - 1)
    if node.value == "&": return 0, min(a[1], b[1])
    if node.value == "+": low, high = a[0] + b[0], a[1] + b[1]
    elif node.value == "*": low, high = a[0] * b[0], a[1] * b[1]
    else: return None
    return (low, high) if high <= row.high else None


def range_sums(loop):
    """{sum name: (largest value, largest step, ids of its updates)} of a loop that only sums, else {}."""
    body = loop.attrs["body"]
    if len(body) < 2 or "step_proof" not in body[-1].attrs or loop.children[0].value != "<": return {}
    index, end = loop.children[0].children
    if _row(index) is None or _row(index).signed or not fixed_end(end): return {}
    held = {index.attrs.get("binding"), end.attrs.get("binding")}
    found, bindings = {}, {}
    for update in body[:-1]:
        if update.kind != "assign" or update.value != "+=" or "replaces_owner" in update.attrs: return {}
        target, amount = update.children
        row, binding = _row(target), target.attrs.get("binding")
        if target.kind != "name" or row is None or row.signed or row.bits not in (32, 64) or binding is None or binding in held: return {}
        bounds = _bounds(amount, index.attrs.get("binding")) if _row(amount) == row else None
        if bounds is None or bounds[1] == 0 or bindings.setdefault(target.value, binding) != binding: return {}
        limit, step, keys = found.get(target.value, (row.high, 0, ()))
        found[target.value] = limit, step + bounds[1], (*keys, id(update))
    pending = [update.children[1] for update in body[:-1]]
    while pending:
        node = pending.pop()
        if node.kind == "name" and node.attrs.get("binding") in bindings.values(): return {}
        pending.extend(node.children)
    return found if all(step <= limit // ROUNDS for limit, step, _ in found.values()) else {}
