"""Recover caller storage behind returned slice descriptors and record fields."""
from crank_lang.ir.origin_verify import DescriptorDefinitions, _descriptor_flow


def _slice_paths(ir, ty, budget):
    pending = [(ty, ())]
    while pending and next(budget, None) is not None:
        ty, path = pending.pop()
        if ty.name == "slice":
            yield path
        elif ty.name in ir.records and len(path) < len(ir.records):
            pending.extend((field.attrs["type"], path + (field.value,))
                           for field in ir.records[ty.name].children)


def sources(ir, definitions, value, fields=()):
    """Walk a projection back across concrete calls, mapping each formal at its use.

    A recursive call can pass a different crop on each iteration. At the
    back edge keep every possible input, discard crops *after* that edge,
    and retain the enclosing ranges passed into the call. An opaque import
    supplies only the input numbers guaranteed by its interface.
    """
    budget = iter(range(1024))
    bodies = {}
    pending = [(value, fields, (), (), False, frozenset())]
    while pending and next(budget, None) is not None:
        node, path, stack, crops, widened, seen = pending.pop()
        key = id(node), path, tuple(frame[3] for frame in stack)
        if key in seen or len(path) > len(ir.records) or len(seen) >= 128:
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
                    pending.append((stack[-1][2][binding], path, stack[:-1], crops, widened, seen))
        elif node.kind == "call" and not node.attrs.get("indirect"):
            callee, args = ir.call_parts(node)
            if callee == "view" and len(args) == 1 and not path:
                pending.append((args[0], (), stack, crops, widened, seen))
                continue
            fn = ir.functions.get(callee)
            if fn is None:
                continue
            params = fn.attrs["params"]
            if callee in ir.imported or len(stack) >= 32 or any(frame[0] == callee for frame in stack):
                origins = ir.imported[callee].origins if callee in ir.imported else range(len(params))
                for i in origins if isinstance(origins, (tuple, range)) else ():
                    if type(i) is int and 0 <= i < min(len(args), len(params)):
                        for field in _slice_paths(ir, params[i].attrs["type"], budget):
                            pending.append((args[i], field, stack, (), True, seen))
                continue
            if callee not in bodies:
                results = []

                def collect(stmt, state):
                    if stmt.kind == "return" and stmt.children:
                        results.append(stmt.children[0])

                _descriptor_flow(fn.children, (), collect)
                bodies[callee] = DescriptorDefinitions(fn, ir), results
            inner, results = bodies[callee]
            actuals = {p.attrs["binding"]: a for p, a in zip(params, args) if "binding" in p.attrs}
            frame = (callee, inner, actuals, id(node))
            pending.extend((result, path, stack + (frame,), crops, widened, seen) for result in results)
