"""Detect the optional hosted Arena runtime without altering domain-free output."""
from frontend import Node, Ty


def uses_arena(ir):
    pending = list(ir.functions.values())
    seen = set()
    while pending:
        value = pending.pop()
        if isinstance(value, (Node, dict, list, tuple)):
            if id(value) in seen: continue
            seen.add(id(value))
        if isinstance(value, Ty):
            if value.name == 'Arena': return True
            pending.extend([value.elem, *value.args])
        elif isinstance(value, Node):
            if value.kind == 'call' and value.children[0].value in {
                    'arena', 'arena_reserve', 'arena_remaining', 'arena_reset'}:
                return True
            pending.extend(value.children)
            pending.extend(value.attrs.values())
        elif isinstance(value, dict): pending.extend(value.values())
        elif isinstance(value, (list, tuple)): pending.extend(value)
    return False
