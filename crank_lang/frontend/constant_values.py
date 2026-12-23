"""Module constants that are records, enums or arrays of them (SPEC.md, Constants).

The initialiser is checked as the body of a hidden function, so names, types,
imports and generics follow the ordinary rules. It is then folded into a
StaticTable and the function is dropped: no backend ever runs it.

A folded value follows its type: int or bool, str for a str or a []u8, a tuple
of elements for an array, a tuple of field values in declaration order for a
record, and (tag, payload) for an enum.
"""
from crank_lang.frontend.frontend import BOOL, STRING, VOID, Fault, Node, _evaluate_constant, _string_literal, is_id, is_token
from crank_lang.integer_types import LANGUAGE_INTEGERS

BYTES = "slice"


def is_text(ty):
    """str, or the []u8 that a string literal also is."""
    return ty == STRING or ty.name == BYTES and ty.elem.name == "u8" and ty.elem.size is None


def function(declaration, table):
    """The hidden function whose result is the constant."""
    init = declaration.children[0]
    if init.kind == "array": init.attrs["constant_array"] = True
    return Node("fn", declaration.token, f"{declaration.value}@const", [Node("return", init.token, None, [init])],
                {"params": [], "return": declaration.attrs["type"], "using": None, "constraints": [], "constant": table})


def element(ty):
    while ty.name == "array": ty = ty.elem
    return ty


def holds_views(checker, ty):
    held = element(ty)
    return held.name == "slice" or checker.view_value(held)


def check_type(checker, ty, node):
    """A constant owns nothing: each read would make another owner."""
    from crank_lang.frontend.traits import implements
    from crank_lang.semantics.ownership import affine, cleanup_trait
    held = element(ty)
    checker.valid_type(held, node, allow_slice=True)
    if ty.name == "array" and ty.elem.name == "array" and holds_views(checker, ty):
        checker.fail("E713", f"A constant {ty} would store views in an inner array", node, "Use str, or one array of records.")
    drop, seen, pending = cleanup_trait(checker, "Cleanup"), set(), [held]
    if affine(held, checker.records) or checker.owns_value(held): checker.fail("E708", f"A constant cannot hold the owning or capability type {held}", node)
    while pending:
        held = element(pending.pop())
        declaration = None if held in seen or is_id(held) else checker.value_declaration(held)
        if declaration is None: continue
        seen.add(held)
        if declaration.kind == "context" or drop is not None and implements(checker, drop, held):
            checker.fail("E708", f"A constant cannot hold {checker.type_display(held)}, which {'is a context' if declaration.kind == 'context' else 'implements Cleanup'}", node)
        pending.extend(held for _, held in checker.value_fields(held))


def fold_all(checker):
    """Give every table its type and values."""
    functions = {fn.attrs["constant"].key: fn for fn in checker.functions.values() if "constant" in fn.attrs}
    folded, folding, cyclic = {}, [], set()

    def table(key, site):
        if key in folded: return folded[key]
        fn = functions[key]
        name = fn.attrs["constant"].name
        if key in folding:
            cycle = folding[folding.index(key):]
            cyclic.update(cycle)
            names = [functions[each].attrs["constant"].name for each in cycle]
            raise Fault("E707", f"Constants depend on each other: {' -> '.join([*names, name])}", site.token)
        ty = fn.attrs["return"]
        if ty == BOOL or ty.name in LANGUAGE_INTEGERS or ty.name in {"str", "slice"}:
            raise Fault("E705", f"Constants of type {ty} need that type written out, not an imported alias", fn.token)
        folding.append(key)
        try: folded[key] = value(fn.children[0].children[0], ty)
        finally: folding.pop()
        return folded[key]

    def value(node, ty):
        if node.kind == "static_table": return table(node.attrs["static_table"].key, node) if node.attrs["static_table"].key else node.attrs["static_table"].values
        if is_text(ty):
            if node.kind == "call" and node.children[0].value == "view" and len(node.children) == 2: node = node.children[1]
            if _string_literal(node): return node.value
        elif ty == BOOL or ty.name in LANGUAGE_INTEGERS and not is_token(ty):
            return _evaluate_constant(node, ty, {}, None)
        elif ty.name == "array" and node.kind == "array":
            if node.attrs.get("filled"): return (value(node.children[0], ty.elem),) * ty.size
            return tuple(value(item, ty.elem) for item in node.children)
        elif checker.value_declaration(ty) is not None and node.kind == "record":
            return tuple(value(node.attrs["fields"][field.value], held) for field, held in checker.value_fields(ty))
        elif checker.value_declaration(ty) is not None and (node.kind == "variant" or "enum_constructor" in node.attrs):
            payload = checker.value_fields(ty)[node.attrs["tag"] - 1][1]
            return node.attrs["tag"], value(node.children[-1], payload) if payload != VOID else None
        raise Fault("E705", "A constant takes literals, other constants, and records, enum values and arrays of them", node.token,
                    f"Found a {ty} that is not known when compiling.")

    try:
        for key, fn in functions.items():
            if key in cyclic: continue  # reported once, from its first constant
            try: fn.attrs["constant"].fill(fn.attrs["return"], table(key, fn))
            except Fault as fault: checker.diagnostics.append(fault.diagnostic)
    finally:
        value = None  # table and value hold each other and the checker through their closure cells


def drop_functions(checker):
    for fn in [fn for fn in checker.functions.values() if "constant" in fn.attrs]:
        del checker.functions[fn.value]
        if fn in checker.program.children: checker.program.children.remove(fn)
