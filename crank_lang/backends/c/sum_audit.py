"""Replay the entry guard of each C slice reduction using concrete IR."""
from crank_lang.integer_types import FIXED_WIDTH_INTEGERS, INTEGER_TYPES
from crank_lang.ir.pass_verify import failure, nodes


def _reject(function, node, reason):
    failure("slice sum validation", function, node, reason)


def magnitude(function, loop, decision, allow64, unsigned, integer, maximum):
    """The wide first pass may replace only a single same-width summation."""
    name, ty = decision
    body = loop.attrs["body"]
    source = loop.children[0].attrs["resolved"]
    widths = (32, 64) if allow64 else (32,)
    if (source.name != "slice" or source.elem != ty or ty.name not in FIXED_WIDTH_INTEGERS
            or INTEGER_TYPES[ty.name].bits not in widths or loop.attrs["mutable"]
            or len(body) != 1 or body[0].kind != "assign" or body[0].value != "+="):
        _reject(function, loop, "invalid magnitude reduction")
    # Check the emitted first-pass types against the IR independently. Include
    # the seed in the absolute bound, even when the seed is the signed minimum.
    row = INTEGER_TYPES[source.elem.name]
    bits = {("uni_u64", "uni_i64"): 64, ("unsigned __int128", "__int128"): 128}.get((unsigned, integer))
    if (bits != row.bits * 2 or not 16 <= maximum <= 1 << 31
            or (maximum + 1) * max(-row.low, row.high) >= 1 << (bits - int(row.signed))):
        _reject(function, loop, "invalid magnitude accumulator or length guard")
    lhs, rhs = body[0].children
    if (lhs.kind != "name" or lhs.value != name or lhs.attrs["resolved"] != ty
            or lhs.attrs["binding"] == loop.attrs["binding"] or rhs.kind != "name"
            or rhs.attrs["binding"] != loop.attrs["binding"] or rhs.attrs["resolved"] != ty):
        _reject(function, body[0], "reduction must add the current slice element")


def _amount(function, update, row, rhs):
    if not row.signed and rhs.kind == "literal" and type(rhs.value) is int and 0 < rhs.value <= row.high:
        return rhs.value
    if rhs.kind == "cast" and rhs.children[0].kind == "name":
        part = INTEGER_TYPES.get(rhs.children[0].attrs["resolved"].name)
        if part and part.bits < row.bits and row.low <= part.low and part.high <= row.high:
            return max(-part.low, part.high)
    _reject(function, update, "unbounded contribution to slice sum")


def bounded_updates(function, loop, decisions):
    """Charge every update once per trip, even across mutually exclusive arms."""
    if loop.children[0].attrs["resolved"].name != "slice":
        _reject(function, loop, "missing fixed slice trip count")
    body = list(nodes(loop.attrs["body"]))
    repeated = {id(child) for n in body if n.kind in {"while", "for"} for child in nodes(n.attrs["body"])}
    updates = {id(n): n for n in body if n.kind == "assign" and n.value == "+=" and id(n) not in repeated}
    for key, (limit, step, sites) in decisions.items():
        charged = 0
        writes = set()
        binding = None
        for site in sites:
            update = updates.pop(site, None)
            if update is None:
                _reject(function, loop, "missing, repeated or nested update")
            lhs, rhs = update.children
            row = INTEGER_TYPES.get(lhs.attrs["resolved"].name)
            if (not row or row.bits not in (32, 64) or lhs.attrs["resolved"] != rhs.attrs["resolved"]
                    or limit != (row.low // 2 if row.signed else row.high)):
                _reject(function, update, "wrong accumulator range")
            if lhs.kind == "index":
                base, index = lhs.children
                if (key != ("element", base.value, base.attrs.get("binding")) or row.signed
                        or base.attrs["resolved"].name != "array" or rhs.kind != "literal"
                        or any(n.kind not in {"name", "literal", "cast", "binary"} or n.value == "+"
                               for n in nodes([index]))):
                    _reject(function, update, "invalid counter array or unchecked index")
            else:
                base = lhs
                if key != base.value:
                    _reject(function, update, "wrong accumulator name")
            root = base.attrs.get("binding")
            if (base.kind != "name" or root is None or root == loop.attrs["binding"]
                    or binding is not None and binding != root):
                _reject(function, update, "unstable accumulator binding")
            binding = root
            writes.add(id(base))
            charged += _amount(function, update, row, rhs)
        if not writes or charged != step or step >= 1 << 64 or 0 < limit < step:
            _reject(function, loop, "entry guard does not cover the accumulated step")
        for n in body:
            if n.kind == "name" and n.attrs.get("binding") == binding and id(n) not in writes:
                _reject(function, n, "unaccounted use of a guarded accumulator")


def _largest(function, node, index):
    """Largest value of an unsigned round amount; rejects what could wrap or call."""
    row = INTEGER_TYPES.get(node.attrs["resolved"].name)
    if row is None or row.signed:
        _reject(function, node, "round amount is not unsigned")
    if node.kind == "literal" and type(node.value) is int and 0 <= node.value <= row.high:
        return node.value
    if node.kind == "name":
        return row.high - (node.attrs.get("binding") == index)
    if node.kind == "index" and node.children[0].kind == "name":
        _largest(function, node.children[1], index)
        return row.high
    if node.kind == "cast":
        return min(row.high, _largest(function, node.children[0], index))
    if node.kind == "binary":
        left, right = (_largest(function, child, index) for child in node.children)
        if node.value == "&":
            return min(left, right)
        if node.value == "%" and node.children[1].kind == "literal" and right:
            return min(left, right - 1)
        if node.value in {"+", "*"}:
            value = left + right if node.value == "+" else left * right
            if value <= row.high:
                return value
    _reject(function, node, "unbounded round amount")


def range_updates(function, loop, decisions):
    """Every round adds each charged step once, and nothing else in the loop writes or reads a sum."""
    guard, body = loop.children[0], loop.attrs["body"]
    index, end = guard.children
    counter = INTEGER_TYPES.get(index.attrs["resolved"].name)
    root = index.attrs.get("binding")
    step = body[-1]
    if end.kind == "member" and end.value == "len" and end.children[0].kind == "name":
        measured = end.children[0].attrs.get("binding")
    else:
        measured = end.attrs.get("binding") if end.kind == "name" else None
    if (guard.value != "<" or counter is None or counter.signed or index.kind != "name" or root is None
            or measured is None and end.kind != "literal" or step.kind != "assign" or step.value != "+="
            or step.children[0].attrs.get("binding") != root or step.children[1].value != 1):
        _reject(function, loop, "missing unsigned unit-step range")
    charged, targets = {}, {}
    for update in body[:-1]:
        if update.kind != "assign" or update.value != "+=" or update.children[0].kind != "name":
            _reject(function, update, "range sum body must only add")
        target, amount = update.children
        row = INTEGER_TYPES.get(target.attrs["resolved"].name)
        binding = target.attrs.get("binding")
        limit, _, sites = decisions.get(target.value, (None, 0, ()))
        if (row is None or row.signed or limit != row.high or amount.attrs["resolved"] != target.attrs["resolved"]
                or sites.count(id(update)) != 1):
            _reject(function, update, "wrong range accumulator")
        if (binding is None or binding in (root, measured)
                or targets.setdefault(target.value, binding) != binding):
            _reject(function, update, "unstable accumulator binding")
        charged.setdefault(target.value, []).append(_largest(function, amount, root))
    if (set(charged) != set(decisions)
            or any(len(charged[name]) != len(sites) or sum(charged[name]) != step or not 0 < step <= limit
                   for name, (limit, step, sites) in decisions.items())):
        _reject(function, loop, "entry guard does not cover the accumulated step")
    for update in body[:-1]:
        if any(n.kind == "name" and n.attrs.get("binding") in targets.values() for n in nodes([update.children[1]])):
            _reject(function, update, "unaccounted use of a guarded accumulator")
