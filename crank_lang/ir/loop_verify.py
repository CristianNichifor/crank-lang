"""Read-only replay of range latches and unchecked integer increments."""
from crank_lang.frontend.frontend import BOOL, Ty, constant_integer
from crank_lang.integer_types import INTEGER_TYPES
from crank_lang.ir import pass_verify


def ranges(fn, stage):
    """A range proof belongs to one final step under a strict typed guard."""
    all_nodes = tuple(pass_verify.nodes(fn.children))
    candidates = {id(n): n for n in all_nodes
                  if "range_step" in n.attrs or "step_proof" in n.attrs or "index_floor" in n.attrs}
    if not candidates:
        return

    def reject(node, reason):
        pass_verify.failure(stage, fn.value, node, "range induction: " + reason)

    # Collect writes once even for nested loops. The generated index has a
    # fresh binding and its only assignment must be the latch itself.
    writes = {}
    for node in all_nodes:
        if node.kind == "assign" or node.kind == "prefix" and node.value in ("mut", "move"):
            place = node.children[0]
            if place.kind == "name":
                writes.setdefault(place.attrs.get("binding"), []).append(node)

    for scope in all_nodes:
        if not scope.attrs.get("range_scope"):
            continue
        block = scope.attrs.get("body", ())
        if not block or block[-1].kind != "while":
            continue
        loop = block[-1]
        body = loop.attrs.get("body", ())
        if not body or not loop.children:
            continue
        guard, step = loop.children[0], body[-1]
        if id(guard) not in candidates and id(step) not in candidates:
            continue
        declarations = [n for n in block[:-1] if n.kind == "bind" and n.attrs.get("loop_index")]
        if len(declarations) != 1:
            reject(step, "missing unique index declaration")
        decl, = declarations
        binding = decl.attrs.get("binding")
        ty = decl.attrs.get("resolved")
        if (binding is None or getattr(ty, 'name', None) not in INTEGER_TYPES or ty.elem is not None
                or len(decl.children) != 1 or decl.children[0].attrs.get("resolved") != ty):
            reject(decl, "invalid index initializer")
        if (guard.kind != "binary" or guard.value != "<" or len(guard.children) != 2
                or guard.attrs.get("resolved") != BOOL):
            reject(guard, "missing strict loop limit")
        if (step.kind != "assign" or step.value != "+=" or len(step.children) != 2
                or "step_proof" not in step.attrs or not step.children[0].attrs.get("loop_step")):
            reject(step, "missing generated increment")
        latched = len(body) == 2 and body[0].attrs.get("latched") is True
        if ("range_step" in step.attrs) != latched:
            reject(step, "step and continue latch disagree")
        index, end = guard.children
        if end.kind == "literal" and (type(end.value) is not int
                                     or not INTEGER_TYPES[ty.name].low <= end.value <= INTEGER_TYPES[ty.name].high):
            reject(guard, "loop limit outside the induction type")
        target, delta = step.children
        if any(n.kind != "name" or n.attrs.get("binding") != binding for n in (index, target)):
            reject(step, "guard and step must use the declared index")
        if (any(n.attrs.get("resolved") != ty for n in (index, end, target, delta))
                or delta.kind != "literal" or type(delta.value) is not int or delta.value != 1):
            reject(step, "expected a same-type unit increment")
        if len(writes.get(binding, ())) != 1:
            reject(step, "another write or mutable loan invalidates the guard")
        if "index_floor" in guard.attrs:
            floor = guard.attrs["index_floor"]
            if type(floor) is not int or floor != constant_integer(decl.children[0]):
                reject(guard, "lower bound does not match the initializer")
            candidates.pop(id(guard))
        candidates.pop(id(step), None)
    if candidates:
        reject(next(iter(candidates.values())), "proof outside a range loop")


def increment(name, node, facts):
    """Recheck the unchecked addition against live bounds at emission."""
    from crank_lang.ir.bounds_facts import VolatileView
    from crank_lang.ir.bounds_audit import _storage

    if node.kind == "assign" and node.value == "+=" and len(node.children) == 2:
        place, delta = node.children
        key = _storage(place)
        if (key is not None and delta.kind == "literal" and type(delta.value) is int
                and delta.value >= 0 and place.attrs.get("resolved") == delta.attrs.get("resolved") == Ty("usize")):
            ceiling = INTEGER_TYPES["usize"].high - delta.value
            for relation, subject, slack, *others in facts:
                if subject != key or type(slack) is not int:
                    continue
                if isinstance(relation, tuple):
                    if (len(relation) == 2 and relation[0] == "limit" and type(relation[1]) is int
                            and not others and slack == 0 and 0 < relation[1] <= ceiling + 1):
                        return
                elif ((type(relation) is int and relation >= 0 or isinstance(relation, VolatileView))
                      and len(others) <= 1 and slack >= -1):
                    # index + slack (+ unsigned addend) < length <= 2**63 - 1.
                    if 0 <= (1 << 63) - 2 - slack <= ceiling:
                        return
    pass_verify.failure("loop step", name, node, "unchecked increment lacks a live upper bound")
