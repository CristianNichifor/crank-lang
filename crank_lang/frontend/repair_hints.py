"""Hints that name the exact form that works. Only a refused program loads this module."""
import difflib

from crank_lang.frontend.error_handlers import included_runs


def missing_field(checker, declaration, member):
    """Suggest a likely spelling or show a short list of visible fields (E107)."""
    if declaration is None: return ""
    local = checker.same_module(declaration)
    names = [field.value for field in declaration.children
             if field.kind == "field" and (local or not field.attrs.get("private"))
             and (member.attrs.get("dyn_argument") or not field.attrs.get("dyn_trait"))]
    if not names: return ""
    matches = difflib.get_close_matches(member.value, names, n=2, cutoff=0.7)
    if len(matches) == 1: return f"Did you mean {matches[0]!r}?"
    if len(names) == 1: return f"The available field is {names[0]}."
    if len(names) > 6: return f"Available fields include {', '.join(names[:6])}."
    return f"Available fields are {', '.join(names[:-1])} and {names[-1]}."


def spelled(node):
    """A place as the source wrote it: a name, its fields and simple indexes; None for anything else."""
    if node.kind == "deref": return spelled(node.children[0])
    if node.kind == "name": return node.value
    if node.kind == "literal" and type(node.value) is int: return str(node.value)
    base = spelled(node.children[0]) if node.kind in {"member", "index", "slice"} else None
    if base is None: return None
    if node.kind == "member": return f"{base}.{node.value}"
    inside = [spelled(bound) for bound in node.children[1:]]
    if None in inside: return None
    if node.kind == "index": return f"{base}[{inside[0]}]"
    first, end = inside  # the parser writes a[i..] as a[i..a.len]
    return f"{base}[{first}..{'' if end == base + '.len' else end}]"


def string_index(checker, source, index):
    """Offer a byte view, with the original spelling for a short literal."""
    place = spelled(source)
    hint = "Index the UTF-8 bytes of a str with view."
    if place and "@" not in place and "__" not in place:
        at = spelled(index)
        access = f"[{at}]" if at and "@" not in at and "__" not in at else ""
        hint = f"Read the UTF-8 bytes with view({place}){access}."
    if source.kind == "name":
        bound = checker.slice_binding(source.value)
        site = bound.site if bound is not None else None
        if not site or site.kind != "bind" or site.attrs.get("mutable") or not site.children or place != site.token.text:
            return hint
        literal = site.children[0]
    elif source.kind == "literal":
        literal = source
        place = checker.hint_local_name(("tag", "data", "raw"))
    else:
        return hint
    token = literal.token
    if not place or literal.kind != "literal" or token.kind != "string" or len(token.text) > 64 or not token.text.isprintable():
        return hint
    return f"{hint} To bind the literal as bytes, write let {place}: []u8 = {token.text}."


def view_field(field, value):
    """How to give a view field its storage (E714)."""
    name = field.value
    if field.attrs["mutable"]:
        return "A mut view field takes a mut []T parameter, or a slice such as a[0..] of a mut array local."
    if value.kind == "call" and value.children[0].kind == "name" and value.children[0].value == "view" and len(value.children) == 2:
        value = value.children[1]
    place = spelled(value)
    if place is None:
        return f"Bind the value to a local first, as in let storage = ..., then write let {name} = view(storage) and give the field {name}."
    form = place if value.kind == "slice" else f"view({place})"
    return f"Bind the view on a line of its own: let {name} = {form}. Then give the field {name}."


def return_union(checker, got, node):
    """Refuse return of a union whose errors the function's enum includes; return when try does not help."""
    want = checker.ret
    # A union that is itself the success value of a nested one is returned as it is.
    if checker.compatible(want.elem, got) or not checker.compatible(want.elem, got.elem): return
    # The result of a test that uses try, or a name that is no enum, is not in records.
    if want.size.name not in checker.records or included_runs(checker, got.size, want.size) is None: return
    place = spelled(node.children[0] if node.kind == "call" else node)
    if place is None or "@" in place or "__" in place: place = "..."  # a name that the compiler made
    elif node.kind == "call": place += "(...)"
    expected, found = checker.distinct_names(want, got)
    checker.fail("E103", f"Expected {expected}, found {found}", node,
                 f"Write return try {place}: try passes on an error that the result includes.")
