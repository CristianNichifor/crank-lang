"""Local advice for unsafe operations. No facts here authorize lowering."""
from crank_lang.frontend.frontend import Diagnostic, in_source_order


def literal(node):
    if node.kind == "literal" and type(node.value) is int:
        return node.value


def extent(checker, pointer):
    """Elements available from the beginning of a known fixed allocation."""
    if pointer.attrs.get("raw_source") or pointer.attrs.get("c_pointer_of"):
        ty = pointer.children[0].attrs["resolved"]
        if ty.name == "array":
            return ty.size if type(ty.size) is int else None
        if ty.name != "slice":
            return 1
    if pointer.kind == "name":
        for scope in reversed(checker.scopes):
            if pointer.value in scope:
                return scope[pointer.value].raw_extent


def offset(checker, pointer, count):
    distance = literal(count)
    if distance == 0:
        return
    size = extent(checker, pointer)
    if distance is not None and size is not None and 0 <= distance < size:
        return
    checker.warnings.append(Diagnostic(
        "W378", "Raw offset is not known to address an element of the allocation", count.token,
        "Check the element count against the original allocation. Never dereference a one-past pointer."))


def arguments(checker, call):
    """Flag simultaneous raw views, not sequential reads followed by writes."""
    seen = writable = raw = False
    for argument in call.children[1:]:
        mutable = argument.kind == "prefix" and argument.value == "mut"
        view = argument.children[0] if mutable else argument
        ty = view.attrs.get("resolved")
        if ty is None or ty.name != "slice":
            continue
        if view.attrs.get("raw_slice") and literal(view.children[1]) == 0:
            continue
        derived = checker.raw_derived_slice(view)
        if seen and (raw or derived) and (writable or mutable):
            checker.warnings.append(Diagnostic(
                "W379", "Raw-derived slice may overlap a simultaneous writable loan", argument.token,
                "Pass disjoint storage or use checked subslices of a single view."))
            return
        seen = True
        writable |= mutable
        raw |= derived


def enforce(checker, diagnostics):
    """Promote only unsafe advice after ordinary checking has finished."""
    codes = {"W378": "E378", "W379": "E379"}
    if diagnostics or not getattr(checker, "warnings", None):
        return diagnostics
    errors = [Diagnostic(codes[d.code], d.message, d.token, d.hint)
              for d in checker.warnings if d.code in codes]
    checker.warnings = [d for d in checker.warnings if d.code not in codes]
    return in_source_order(errors)
