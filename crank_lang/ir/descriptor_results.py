"""Recover caller storage behind returned slice descriptors and record fields."""
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.descriptor_flow import _descriptor_flow


def _slice_paths(ir, ty, budget):
    pending = [(ty, ())]
    while pending and next(budget, None) is not None:
        ty, path = pending.pop()
        if ty.name == "slice":
            yield path
        elif ty.name in ir.records and len(path) < len(ir.records):
            pending.extend((field.attrs["type"], path + (field.value,))
                           for field in ir.records[ty.name].children)


def _projected_type(ir, ty, path):
    for name in path:
        record = ir.records.get(ty.name)
        if record is None:
            return None
        ty = next((f.attrs["type"] for f in record.children if f.value == name), None)
        if ty is None:
            return None
    return ty


def projection_summary(ir, name):
    """Prove field-by-field slice transfers using immutable values only.

    A summary row names a result field, parameter position, parameter field
    and half-open crop relative to that field. None as upper bound means
    through its end. Abort the *whole* summary for any unknown return path.
    Recursive calls take the least fixed point over finite returns. An
    expanding set of offsets falls back to enclosing ranges.
    """
    fn = ir.functions[name]
    params = fn.attrs["params"]
    positions = {p.attrs["binding"]: i for i, p in enumerate(params) if "binding" in p.attrs}
    budget = iter(range(1024))

    class Unknown(Exception):
        pass

    def step():
        if next(budget, None) is None:
            raise Unknown

    results, bindings = [], {}

    def collect(stmt, state):
        if stmt.kind == "return" and stmt.children:
            results.append(stmt.children[0])
        if stmt.kind == "bind" and stmt.children and not stmt.attrs.get("mutable") and not stmt.attrs.get("alias_mutable"):
            bindings[stmt.attrs["binding"]] = stmt.children[0]

    def project(node, path, depth):
        step()
        if depth >= 32:
            raise Unknown
        if node.kind == "member":
            yield from project(node.children[0], (node.value,) + path, depth + 1)
        elif node.kind == "record" and path and path[0] in node.attrs["fields"]:
            yield from project(node.attrs["fields"][path[0]], path[1:], depth + 1)
        elif node.kind == "name":
            key = node.attrs.get("binding")
            if key in bindings:
                yield from project(bindings[key], path, depth + 1)
            elif key in positions and not params[positions[key]].attrs.get("mutable"):
                yield positions[key], path, 0, None
            else:
                raise Unknown
        elif node.kind == "slice" and not path:
            base, start, end = node.children
            if start.kind != "literal" or type(start.value) is not int:
                raise Unknown
            if end.kind == "literal" and type(end.value) is int:
                limit = end.value
            elif (base.kind == "name" and end.kind == "member" and end.value == "len"
                  and end.children[0].attrs.get("binding") == base.attrs.get("binding")):
                limit = None
            else:
                raise Unknown
            if start.value < 0 or limit is not None and limit < start.value:
                raise Unknown
            for index, field, lo, hi in project(base, (), depth + 1):
                if hi is not None and lo + start.value > hi:
                    raise Unknown
                yield index, field, lo + start.value, hi if limit is None else lo + limit
        elif node.kind == "call" and not node.attrs.get("indirect"):
            callee, args = ir.call_parts(node)
            if callee != name:
                raise Unknown
            for target, i, suffix, start, end in rows:
                step()
                if target == path:
                    for index, field, lo, hi in project(args[i], suffix, depth + 1):
                        if hi is not None and lo + start > hi:
                            raise Unknown
                        yield index, field, lo + start, hi if end is None else lo + end
        else:
            raise Unknown

    try:
        paths = list(_slice_paths(ir, fn.attrs["return"], budget))
        step()
        if not paths:
            return ()
        _descriptor_flow(fn.children, (), collect)
        rows = set()
        for _ in range(32):
            found = {(path, *item) for path in paths for node in results for item in project(node, path, 0)}
            if rows == found:
                if set(paths) != {row[0] for row in rows}:
                    return ()
                for path, i, field, _, _ in rows:
                    if _projected_type(ir, params[i].attrs["type"], field) != _projected_type(ir, fn.attrs["return"], path):
                        return ()
                return tuple(sorted(rows, key=lambda row: (*row[:-1], -1 if row[-1] is None else row[-1])))
            rows = found
    except Unknown:
        pass
    finally:
        project = None  # its own closure cell would keep the program until a full collection
    return ()


def _results(fn):
    """The expressions that a function returns."""
    results = []

    def collect(stmt, state):
        if stmt.kind == "return" and stmt.children:
            results.append(stmt.children[0])

    _descriptor_flow(fn.children, (), collect)
    return results


def returned_parameters(ir, name):
    """Positions of the parameters whose storage a result may hold, through mutual recursion too.

    Take the least fixed point over the functions that the results call, without paths or offsets.
    Every position counts for a function with a result that this replay cannot follow.
    """
    from crank_lang.ir.origin_verify import DescriptorDefinitions
    budget = iter(range(1024))
    bodies, found = {}, {name: set()}

    def replay(callee):
        fn = ir.functions[callee]
        params = fn.attrs["params"]
        if callee not in bodies:
            bodies[callee] = _results(fn), DescriptorDefinitions(fn, ir), {
                p.attrs["binding"]: i for i, p in enumerate(params) if "binding" in p.attrs and not p.attrs.get("mutable")}
        results, definitions, positions = bodies[callee]
        reached, seen, pending = set(), set(), list(results)
        while pending:
            node = pending.pop()
            if id(node) in seen:
                continue
            seen.add(id(node))
            if next(budget, None) is None:
                return set(range(len(params)))
            key = node.attrs.get("binding")
            if node.kind == "literal":
                continue
            elif node.kind == "name" and key in positions:
                reached.add(positions[key])
            elif node.kind == "name" and key in definitions.fixed and key not in definitions.aliases:
                pending.append(definitions.fixed[key])
            elif node.kind in {"member", "slice", "index", "deref"} or node.kind == "prefix" and node.value in {"ref", "move", "try"}:
                pending.append(node.children[0])
            elif node.kind == "record":
                pending.extend(node.attrs["fields"].values())
            elif node.kind == "call" and not node.attrs.get("indirect"):
                called, args = ir.call_parts(node)
                if called == "view" and len(args) == 1:
                    pending.append(args[0])
                elif called in ir.functions and called not in ir.imported:
                    pending.extend(args[i] for i in found.setdefault(called, set()))
                else:
                    return set(range(len(params)))
            else:
                return set(range(len(params)))
        return reached

    grows = True
    while grows:
        grows, known = False, len(found)
        for callee in list(found):
            reached = replay(callee) - found[callee]  # may add the functions that it calls
            found[callee] |= reached
            grows = grows or bool(reached)
        grows = grows or len(found) > known
    return sorted(found[name])


def sources(ir, definitions, value, fields=()):
    """Walk a projection back across concrete calls, mapping each formal at its use.

    For stable recursive transfers or precise imports, apply each selected
    field's crop at the call site. Otherwise keep every possible lender and
    its enclosing range. Discard offsets taken after an unknown crop.
    """
    from crank_lang.ir.origin_verify import DescriptorDefinitions
    budget = iter(range(1024))
    bodies, summaries, positions, visited = {}, {}, {}, set()
    pending = [(value, fields, (), (), False, frozenset())]
    while pending:
        if next(budget, None) is None:
            raise IRInvariantError("descriptor source budget exhausted", value)
        node, path, stack, crops, widened, seen = pending.pop()
        # Two results with the same expression, or two orders of the same steps, lead to one state.
        state = (id(node), path, tuple(frame[3] for frame in stack),
                 tuple(crop if isinstance(crop, tuple) else id(crop) for crop in crops), widened, seen)
        if state in visited:
            continue
        visited.add(state)
        key = id(node), path, tuple(frame[3] for frame in stack)
        if len(seen) >= 128:
            raise IRInvariantError("descriptor source depth exhausted", value)
        if key in seen or len(path) > len(ir.records):
            continue
        seen = seen | {key}
        local = stack[-1][1] if stack else definitions
        if not stack and not path and node.kind != "call":
            yield node, (), crops, widened
        elif node.kind == "member":
            pending.append((node.children[0], (node.value,) + path, stack, crops, widened, seen))
        elif node.kind == "record" and path:
            field = node.attrs["fields"].get(path[0])
            if field is not None:
                pending.append((field, path[1:], stack, crops, widened, seen))
        elif node.kind == "prefix" and node.value in {"ref", "mut", "move"}:
            pending.append((node.children[0], path, stack, crops, widened, seen))
        elif node.kind == "slice" and not path:
            pending.append((node.children[0], (), stack, (node,) + crops, widened, seen))
        elif node.kind == "name":
            binding = node.attrs.get("binding")
            reaching = tuple(local._sources(node, path)) or ((local.fixed.get(binding), path),)
            for source, suffix in reaching:
                if source is not None:
                    pending.append((source, suffix, stack, crops, widened, seen))
                elif not stack and binding is not None:
                    yield node, path, crops, widened
                elif stack and binding in stack[-1][2]:
                    # What was seen inside the callee ends with it: its cycles do not come back.
                    pending.append((stack[-1][2][binding], path, stack[:-1], crops, widened, stack[-1][4]))
        elif node.kind == "call" and not node.attrs.get("indirect"):
            callee, args = ir.call_parts(node)
            if callee == "view" and len(args) == 1 and not path:
                pending.append((args[0], (), stack, crops, widened, seen))
                continue
            fn = ir.functions.get(callee)
            if fn is None:
                continue
            params = fn.attrs["params"]
            recursive = any(frame[0] == callee for frame in stack)
            imported = ir.imported.get(callee)
            if recursive or imported:
                if callee not in summaries:
                    summaries[callee] = imported.projections if imported else projection_summary(ir, callee)
                rows = summaries[callee]
                if (not isinstance(rows, tuple) or len(rows) > 1024
                        or any(not isinstance(row, tuple) or len(row) != 5
                               or not isinstance(row[0], tuple) or not isinstance(row[2], tuple) for row in rows)):
                    raise IRInvariantError("invalid returned descriptor projection", node)
                selected = [row for row in rows if row[0] == path]
                if selected:
                    target = _projected_type(ir, fn.attrs["return"], path)
                    for _, i, field, lo, hi in selected:
                        if (type(i) is not int or not 0 <= i < min(len(args), len(params))
                                or imported and i not in (imported.origins or ())
                                or target is None or target.name != "slice"
                                or _projected_type(ir, params[i].attrs["type"], field) != target
                                or type(lo) is not int or lo < 0
                                or hi is not None and (type(hi) is not int or hi < lo)):
                            raise IRInvariantError("invalid returned descriptor projection", node)
                        pending.append((args[i], field, stack, ((lo, hi),) + crops, widened, seen))
                    continue
            if callee in ir.imported or len(stack) >= 32 or recursive:
                if callee in ir.imported:
                    origins = ir.imported[callee].origins
                else:
                    if callee not in positions:
                        positions[callee] = tuple(returned_parameters(ir, callee))
                    origins = positions[callee]
                for i in origins if isinstance(origins, (tuple, range)) else ():
                    if type(i) is int and 0 <= i < min(len(args), len(params)):
                        for field in _slice_paths(ir, params[i].attrs["type"], budget):
                            pending.append((args[i], field, stack, (), True, seen))
                if next(budget, None) is None:
                    raise IRInvariantError("descriptor source budget exhausted", value)
                continue
            if callee not in bodies:
                bodies[callee] = DescriptorDefinitions(fn, ir), _results(fn)
            inner, results = bodies[callee]
            actuals = {p.attrs["binding"]: a for p, a in zip(params, args) if "binding" in p.attrs}
            frame = (callee, inner, actuals, id(node), seen)
            pending.extend((result, path, stack + (frame,), crops, widened, seen) for result in results)
