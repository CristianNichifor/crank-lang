"""A declaration under a reserved name is one mistake (E104), and not one more at each use of it.

The declaration and its uses get a private name, so the rest of the program is checked as if the
name were free: what it reports beside the E104 is another mistake.
"""
from crank_lang.frontend.frontend import Diagnostic, Node, Ty

_DECLARATIONS = frozenset({"fn", "foreign_allocator", "type", "context", "enum"})
_KEY = "reserved_declarations"
# Messages leave out such a prefix (GenericData.readable). No module has this number.
_PREFIX = "m999999999__"


def set_aside(program, reserved):
    """The E104 of each declaration in program whose name is in reserved; renames these declarations.

    A second check of the same tree finds the new names, so the program keeps the errors.
    """
    declared = [n for n in program.children if n.kind in _DECLARATIONS and n.value in reserved
                and not (n.value == "IO" and n.attrs.get("intrinsic"))]
    if not declared: return list(program.attrs.get(_KEY, ()))
    found = [Diagnostic("E104", f"Reserved declaration name {n.value}", n.token) for n in declared]
    functions = {n.value: len(n.attrs["params"]) for n in declared if n.kind == "fn"}
    # The parser writes void itself, for a function without a result and a variant without a payload.
    types = {n.value for n in declared if n.kind in {"type", "context", "enum"}} - {"void"}
    # The payload record Type@Node of a variant with fields belongs to its enum.
    types.update([n.value for n in program.children if n.kind == "type" and n.value.partition("@")[0] in types])
    program.attrs[_KEY] = tuple(found)
    _rename(program, types, functions, {id(n) for n in declared})
    return found


def _rename(program, types, functions, declared):
    seen, pending = set(), [(program, False)]

    def renamed(ty):
        if ty.elem is None and not ty.args and ty.size is None: return Ty(_PREFIX + ty.name) if ty.name in types else ty
        size = renamed(ty.size) if isinstance(ty.size, Ty) else ty.size
        return Ty(ty.name, renamed(ty.elem) if ty.elem is not None else None, size, tuple(renamed(a) if isinstance(a, Ty) else a for a in ty.args))

    def inside(value):
        """value with its types renamed; the nodes in it wait in pending."""
        if isinstance(value, Ty): return renamed(value)
        if isinstance(value, Node): pending.append((value, False))
        elif isinstance(value, list): value[:] = map(inside, value)
        elif isinstance(value, tuple): return tuple(map(inside, value))
        elif isinstance(value, dict):
            for key in value: value[key] = inside(value[key])
        return value

    while pending:
        node, called = pending.pop()
        if id(node) in seen: continue
        seen.add(id(node))
        attrs, kind = node.attrs, node.kind
        if called: use = node.value in functions
        elif kind == "name": use = node.value in types or node.value in functions
        else: use = id(node) in declared or kind in {"type", "record", "with"} and node.value in types
        if use: node.value = _PREFIX + node.value
        for key in ("enum", "using"):
            if isinstance(attrs.get(key), str) and attrs[key] in types: attrs[key] = _PREFIX + attrs[key]
        children = node.children
        if kind == "call" and children[0].kind == "name":
            # With another number of arguments it is the builtin that is called.
            if functions.get(children[0].value) == len(children) - 1: pending.append((children[0], True))
            children = children[1:]
        pending.extend((child, False) for child in children)
        # Type in comptime T: Type is the builtin.
        comptime = kind == "param" and attrs.get("type") == Ty("Type") and attrs.get("comptime")
        for key, value in attrs.items():
            if key == _KEY or comptime and key == "type": continue
            if key == "type_params":
                pending.extend((parameter, False) for parameter in value if parameter.attrs.get("type") != Ty("Type"))
            elif isinstance(value, (Ty, Node, list, tuple, dict)): attrs[key] = inside(value)
