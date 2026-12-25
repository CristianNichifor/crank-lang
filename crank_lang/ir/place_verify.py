"""Re-derive separation of concurrent argument loans and record-field slices.

Use concrete binding identities, never frontend span / apart annotations.
A checked expression is interpreted over mathematical integers: if evaluating
it traps, the simultaneous loans are never formed.
"""
from dataclasses import dataclass
from itertools import combinations

from crank_lang.frontend.frontend import expression_children
from crank_lang.integer_types import INTEGER_RANGES
from crank_lang.ir.descriptor_results import sources as descriptor_sources
from crank_lang.ir.origin_verify import DescriptorDefinitions
from crank_lang.ir.pass_verify import failure
from crank_lang.ir.shared_bodies import listing


def _add(a, b, scale=1):
    if a is None or b is None:
        return None
    terms = a.copy()
    for symbol, count in b.items():
        terms[symbol] = terms.get(symbol, 0) + scale * count
    return {s: n for s, n in terms.items() if n}


# Index expressions can select the same element even when their bindings
# differ. Keep their position for comparing projections, never their value.
_INDEX = object()


def _place(node):
    path = []
    while node.kind in ("member", "index"):
        path.append(_INDEX if node.kind == "index" else node.value)
        node = node.children[0]
    if node.kind == "name" and "binding" in node.attrs:
        return node.attrs["binding"], tuple(reversed(path))
    return None


def _overlap(left, right):
    """Only field divergence before the first index separates two loans."""
    for a, b in zip(left, right):
        if a is _INDEX or b is _INDEX:
            return True
        if a != b:
            return False
    return True


def _form(node, stable, base, depth=0):
    """None as a term key denotes the constant coefficient."""
    if depth > 128:
        return None
    if node.kind == "literal" and type(node.value) is int:
        return {None: node.value}
    if node.kind == "name":
        key = node.attrs.get("binding")
        return {stable[key]: 1} if key in stable else None
    if (node.kind == "member" and node.value == "len" and base is not None
            and _place(node.children[0]) == base):
        if _INDEX in base[1]:
            # Different elements may store different lengths. Only a fixed
            # array has the same length for every choice of index.
            ty = node.children[0].attrs["resolved"]
            return {None: ty.size} if ty.name == "array" and type(ty.size) is int else None
        return {"len": 1}
    if node.kind == "prefix" and node.value == "-":
        return _add({}, _form(node.children[0], stable, base, depth + 1), -1)
    if node.kind != "binary" or node.value not in {"+", "-", "*"}:
        return None
    left, right = (_form(c, stable, base, depth + 1) for c in node.children)
    if node.value != "*":
        return _add(left, right, 1 if node.value == "+" else -1)
    if left is None or right is None:
        return None
    if left.keys() - {None}:
        left, right = right, left
    return None if left.keys() - {None} else _add({}, right, left.get(None, 0))


def _guards(test, truth, stable):
    pending = [(test, truth)]
    while pending:
        node, positive = pending.pop()
        if node.kind == "prefix" and node.value == "!":
            pending.append((node.children[0], not positive))
        if node.kind != "binary":
            continue
        if node.value == ("and" if positive else "or"):
            pending.extend((child, positive) for child in node.children)
            continue
        reverse = {"<": ">=", "<=": ">", ">": "<=", ">=": "<", "==": "!=", "!=": "=="}
        if node.value not in reverse:
            continue
        op = node.value if positive else reverse[node.value]
        if op == "!=":
            continue
        left, right = (_form(c, stable, None) for c in node.children)
        delta = _add(right, left, -1)
        if delta is None:
            continue
        offset = delta.pop(None, 0)
        if sorted(delta.values()) != [-1, 1]:
            continue
        x, y = sorted(delta, key=delta.get)
        if op in ("<", "<=", "=="):
            yield x, y, int(op == "<") - offset
        if op in (">", ">=", "=="):
            yield y, x, int(op == ">") + offset


def _ordered(end, start, edges, ranges):
    delta = _add(start, end, -1)
    if delta is None:
        return False
    minimum = delta.pop(None, 0)
    # Derive a lower bound for each positive term relative to a negative
    # term using bounded relaxation. Use each coefficient at most once.
    for source in list(delta):
        if delta[source] >= 0:
            continue
        distances = {source: 0}
        for _ in range(min(32, len(edges))):
            changed = False
            for x, y, gap in edges:
                if x in distances and (y not in distances or distances[y] < distances[x] + gap):
                    distances[y] = distances[x] + gap
                    changed = True
            if not changed:
                break
        for target, gap in distances.items():
            n = min(-delta[source], delta.get(target, 0))
            if n > 0 and gap >= 0:
                minimum += n * gap
                delta[source] += n
                delta[target] -= n
    return minimum + sum(k * ranges[s][k < 0] for s, k in delta.items()) >= 0


def _check_arguments(ir, stage, name, call):
    """Exclusive loans cannot share a place or a prefix of its field path."""
    callee, args = ir.call_parts(call)
    target = ir.functions.get(callee)
    if target is None:
        return
    seen = []
    for arg, param in zip(args, target.attrs["params"]):
        mutable = param.attrs.get("mutable")
        if not (mutable or param.attrs.get("readonly") or arg.kind == "slice"):
            continue
        place = arg.children[0] if arg.kind == "deref" else arg
        if place.kind == "prefix" and place.value in ("ref", "mut"):
            place = place.children[0]
        part = place.kind == "slice"
        path = _place(place.children[0] if part else place)
        if path is None:
            continue
        root, fields = path
        for other, prior, exclusive, sliced in seen:
            if other != root or not (exclusive or mutable) or (part and sliced):
                continue  # Two slices need the endpoint analysis below.
            if _overlap(fields, prior):
                failure(stage, name, arg, "exclusive call argument overlaps another loan")
        seen.append((root, fields, mutable, part))


@dataclass(frozen=True)
class _LoopRoot:
    place: tuple


def _spans(value, descriptors, stable, states, seen=None, budget=None):
    """Track offsets through assignments, snapshots and direct slice results."""
    if seen is None:
        seen = {}
        budget = iter(range(1024))
    key = id(value)
    if key in seen:
        seen[key] = True
        return ()
    if len(seen) >= 128 or next(budget, None) is None:
        return ()
    seen[key] = False
    spans = _replay(value, descriptors, stable, states, seen, budget)
    if not seen.pop(key):
        return spans

    # Along a cycle every copy or checked subslice is contained in its
    # predecessor. Widen the first visit to an enclosing interval for all
    # subsequent visits. A loop-local scalar can change between visits.
    ir, _ = states

    def invariant(bound):
        if bound is not None and all(sym in (None, "len") or ir.binding_info[sym].get("kind") == "parameter"
                                     for sym in bound):
            return bound
        return None

    return tuple((root if isinstance(root, _LoopRoot) else _LoopRoot(root),
                  invariant(start), invariant(end)) for root, start, end in spans)


def _replay(value, descriptors, stable, states, seen, budget):
    ir, definitions = states
    if value.kind == "prefix" and value.value in {"ref", "mut", "move"}:
        return _spans(value.children[0], descriptors, stable, states, seen, budget)
    if value.kind == "call":
        return _returned(value, (), descriptors, stable, states, seen, budget)
    if value.kind == "slice":
        base = _place(value.children[0])
        spans = _spans(value.children[0], descriptors, stable, states, seen, budget)
        return tuple(_subspan(value, stable, base, *span) for span in spans)
    base = _place(value)
    if base is None:
        if value.kind == "member" and value.attrs["resolved"].name == "slice":
            fields = []
            while value.kind == "member":
                fields.append(value.value)
                value = value.children[0]
            return _returned(value, tuple(reversed(fields)), descriptors, stable, states, seen, budget)
        return ()
    name = value
    while name.kind in {"index", "member"}:
        name = name.children[0]
    if base[1] and _INDEX not in base[1] and value.attrs["resolved"].name == "slice":
        return _returned(name, base[1], descriptors, stable, states, seen, budget)
    sources = definitions.reaching(name) if not base[1] else ()
    if sources:
        spans = []
        for source in sources:
            if source is None:
                spans.append((base, {}, {"len": 1}))
            else:
                spans.extend(_spans(source, descriptors, stable, states, seen, budget))
        return tuple(spans)
    # Wildcard indices may denote different elements. Never equate the
    # lengths of descriptors stored in those elements.
    length = {"len": 1}
    if _INDEX in base[1]:
        ty = value.attrs["resolved"]
        length = {None: ty.size} if ty.name == "array" and type(ty.size) is int else None
    return descriptors.get(base, ((base, {}, length),))


def _returned(value, fields, descriptors, stable, states, seen, budget):
    alternatives = []
    for source, path, crops, widened in descriptor_sources(*states, value, fields):
        if path:
            spans = (((source.attrs["binding"], path), {}, {"len": 1}),)
        else:
            spans = _spans(source, descriptors, stable, states, seen, budget)
        for crop in crops:
            if isinstance(crop, tuple):
                lo, hi = crop
                spans = tuple((root, start, end) if isinstance(root, _LoopRoot) else
                              (root, _add(start, {None: lo}), end if hi is None else _add(start, {None: hi}))
                              for root, start, end in spans)
                continue
            base = _place(crop.children[0])
            spans = tuple(_subspan(crop, {}, base, *span) for span in spans)
        for root, start, end in spans:
            if widened and not isinstance(root, _LoopRoot):
                root = _LoopRoot(root)
            alternatives.append((root, start, end))
    return tuple(alternatives)


def _subspan(value, stable, base, root, start, end):
    if isinstance(root, _LoopRoot):
        # The true start may advance on every iteration. Cropping from
        # the first start would under-approximate later fixed-size views.
        return root, start, end

    def absolute(bound):
        delta = _form(bound, stable, base)
        if delta is None:
            return None
        length = delta.pop("len", 0)
        if length:
            delta = _add(delta, _add(end, start, -1), length)
        return _add(start, delta)

    return root, absolute(value.children[1]), absolute(value.children[2])


def _remember_descriptors(node, descriptors, stable, redirected, states):
    key = node.attrs["binding"]
    if key in redirected:
        return
    value = node.children[0]
    if node.attrs.get("borrow_alias") or node.attrs["resolved"].name == "slice":
        descriptors[key, ()] = _spans(value, descriptors, stable, states)


def _parts_apart(left, right, descriptors, stable, ranges, edges, states):
    """Whether no span of one view meets a span of the other, read again for the definition being looked at."""
    definitions, descriptors = states[1], descriptors.copy()

    def renew(value):
        for name in listing([value]):
            key = name.attrs.get("binding") if name.kind == "name" else None
            if key in definitions.fixed and (key, ()) in descriptors:
                renew(definitions.fixed[key])
                descriptors[key, ()] = _spans(definitions.fixed[key], descriptors, stable, states)

    found = []
    for value in (left, right):
        renew(value)
        found.append(_spans(value, descriptors, stable, states))
    return bool(found[0] and found[1]) and all(
        getattr(a, "place", a) != getattr(b, "place", b) or _ordered(end, lo, edges, ranges) or _ordered(hi, start, edges, ranges)
        for a, start, end in found[0] for b, lo, hi in found[1])


def _check_descriptors(stage, name, loans, descriptors, stable, ranges, guards, states):
    """Different descriptors may carry overlapping parts of one allocation."""
    if len(loans) < 2:
        return
    edges = None
    spans = []
    for value, mutable in loans:
        for root, lo, hi in _spans(value, descriptors, stable, states):
            if isinstance(root, _LoopRoot):
                root = root.place
            base = _place(value.children[0] if value.kind == "slice" else value) or id(value)
            for previous, other, start, end, exclusive, prior in spans:
                if base == previous or root != other or not (mutable or exclusive):
                    continue
                if edges is None:
                    edges = [e for cond, truth in guards() for e in _guards(cond, truth, stable)]
                if not (_ordered(end, lo, edges, ranges) or _ordered(hi, start, edges, ranges)
                        or states[1].apart_by_definition(value, prior, lambda: _parts_apart(
                            value, prior, descriptors, stable, ranges, edges, states))):
                    failure(stage, name, value, "cannot rederive disjoint descriptor loans")
            spans.append((base, root, lo, hi, mutable, value))


# Only these introduce or combine loans, or guard the loans below them.
_PLACES = ("bind", "for", "destructure", "call", "record", "if")


def _paths(body):
    """The branch conditions enclosing each node, in `pass_verify.nodes` order."""
    pending = [(n, ()) for n in reversed(body)]
    while pending:
        node, guards = pending.pop()
        yield guards
        for key in ("arms", "else", "body"):
            path = guards
            if node.kind == "if" and key in ("body", "else"):
                path += ((node.children[0], key == "body"),)
            pending.extend((c, path) for c in reversed(node.attrs.get(key, ())))
        pending.extend((c, guards) for c in reversed(expression_children(node)))


def verify_places(ir, stage, bodies=None):
    for name, fn in ir.functions.items():
        body = listing(fn.children) if bodies is None else bodies.of(fn)
        # Keep immutable snapshots separate from reaching assignments.
        redirected = {
            path[0] for stmt in body
            if stmt.kind == "assign" and stmt.children[0].kind in ("name", "member")
            and (path := _place(stmt.children[0])) is not None
        }
        states = ir, DescriptorDefinitions(fn, ir, body)
        descriptors = {}
        stable, ranges = {}, {"len": INTEGER_RANGES["usize"]}

        def remember(node):
            key = node.attrs.get("binding")
            info = ir.binding_info.get(key, {})
            ty = info.get("type")
            if (ty is None or ty.name not in INTEGER_RANGES or info.get("mutable")
                    or node.attrs.get("mutable") or node.attrs.get("borrow_alias")):
                return
            stable[key] = key
            ranges[key] = INTEGER_RANGES[ty.name]
            if node.kind == "bind" and node.children[0].kind == "name":
                source = node.children[0].attrs.get("binding")
                stable[key] = stable.get(source, key)

        for param in fn.attrs["params"]:
            remember(param)
        paths, walk = [], _paths(fn.children)

        def guards():
            # Few loans meet, so most functions never need their branch paths.
            # Stop at this node: a later malformed one must not hide its failure.
            while len(paths) <= position:
                paths.append(next(walk))
            return paths[position]

        for position, node in enumerate(body):
            if node.kind not in _PLACES:
                continue
            if node.kind == "if":
                node.children[0]  # A branch without its condition is malformed.
                continue
            if node.kind in ("bind", "for"):
                remember(node)
            if node.kind == "bind" and node.children and node.attrs.get("binding") is not None:
                _remember_descriptors(node, descriptors, stable, redirected, states)
            if node.kind == "destructure":
                for binding in node.attrs["bindings"]:
                    remember(binding)
            if node.kind in ("call", "record"):
                loans, views = [], []
                if node.kind == "call":
                    _check_arguments(ir, stage, name, node)
                    for arg in node.children[1:]:
                        mutable = arg.kind == "prefix" and arg.value == "mut"
                        value = arg.children[0] if mutable else arg
                        ty = value.attrs.get("resolved")
                        if ty and (ty.name == "slice" or (mutable and ty.name in ("array", "buffer"))):
                            views.append((value, mutable))
                        if value.kind == "slice":
                            loans.append((value, mutable))
                else:
                    fields = node.attrs.get("fields", {})
                    ty = node.attrs.get("resolved")
                    record = ir.records.get(ty.name) if ty else None
                    if record:
                        for field in record.children:
                            value = fields.get(field.value)
                            if value and field.attrs["type"].name == "slice":
                                views.append((value, field.attrs.get("mutable")))
                            if value and value.kind == "slice":
                                loans.append((value, field.attrs.get("mutable")))
                _check_descriptors(stage, name, views, descriptors, stable, ranges, guards, states)
                edges = None
                for (a, writes_a), (b, writes_b) in combinations(loans, 2):
                    if not (writes_a or writes_b):
                        continue
                    base, other = _place(a.children[0]), _place(b.children[0])
                    if base is None or other is None or base[0] != other[0]:
                        continue
                    if base != other:
                        if _overlap(base[1], other[1]):
                            failure(stage, name, b, "cannot separate indexed subslice projections")
                        continue
                    if edges is None:
                        edges = [edge for guard, truth in guards() for edge in _guards(guard, truth, stable)]
                    lo, hi, other_lo, other_hi = (_form(c, stable, base)
                                                 for c in (*a.children[1:], *b.children[1:]))
                    if not (_ordered(hi, other_lo, edges, ranges) or _ordered(other_hi, lo, edges, ranges)):
                        failure(stage, name, b, "cannot rederive disjoint subslice loans")
