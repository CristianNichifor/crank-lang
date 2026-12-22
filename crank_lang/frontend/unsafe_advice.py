"""Local advice for unsafe operations. No facts here authorize lowering."""
from dataclasses import dataclass

from crank_lang.frontend.frontend import Diagnostic, in_source_order, plain_layout


@dataclass(frozen=True)
class Span:
    """Byte coordinates relative to the original allocation, even after c.cast."""
    root: object
    start: int
    end: int


def literal(node):
    if node.kind == "literal" and type(node.value) is int:
        return node.value
    if node.kind == "prefix" and node.value == "-" and node.children[0].kind == "literal" and type(node.children[0].value) is int:
        return -node.children[0].value


def binding(checker, node):
    if node.kind == "name":
        for scope in reversed(checker.scopes):
            if node.value in scope:
                return scope[node.value]


def address(checker, pointer):
    """Snapshot storage identity before lowering erases the pointer operation."""
    while pointer.attrs.get("c_cast"):
        pointer = pointer.children[0]
    if pointer.attrs.get("raw_source") or pointer.attrs.get("c_pointer_of"):
        place = pointer.children[0]
        layout = plain_layout(place.attrs["resolved"])
        if layout:
            owner = binding(checker, place)
            # Do not distinguish names of borrowed projections or aliases.
            if owner is not None and owner.borrowed_alias:
                owner = None
            return Span(owner, 0, layout[0])
    entry = checker.raw_offsets.get(id(pointer))
    if entry and entry[0] is pointer:
        return entry[1]
    owner = binding(checker, pointer)
    if owner is not None:
        return owner.raw_span


def byte_count(pointer, count):
    elements = literal(count) if count is not None else 1
    ty = pointer.attrs.get("resolved")
    layout = plain_layout(ty.args[0]) if ty and ty.args else None
    if elements is not None and layout and layout[0]:
        return elements * layout[0]


def offset(checker, node, pointer, count):
    span = address(checker, pointer)
    if literal(count) == 0:
        checker.raw_offsets[id(node)] = (node, span)
        return
    delta = byte_count(pointer, count)
    if span and delta is not None:
        start = span.start + delta
        if 0 <= start < span.end:
            checker.raw_offsets[id(node)] = (node, Span(span.root, start, span.end))
            return
    checker.warnings.append(Diagnostic(
        "W378", "Raw offset is not known to address an element of the allocation", count.token,
        "Check the element count against the original allocation. Never dereference a one-past pointer."))


def check_size(checker, pointer, count=None):
    span = address(checker, pointer)
    size = byte_count(pointer, count)
    if span and size is not None and span.start + size > span.end:
        checker.warnings.append(Diagnostic(
            "W378", "Raw access extends beyond its backing allocation", (count or pointer).token,
            "Reduce the element count to fit the bytes remaining after the offset and cast."))


def view_span(checker, view):
    if view.attrs.get("raw_slice"):
        pointer, count = view.children
        size = byte_count(pointer, count)
        if literal(count) == 0:
            return Span(None, 0, 0)
        span = address(checker, pointer)
        if span and size is not None and span.start + size <= span.end:
            return Span(span.root, span.start, span.start + size)
    owner = binding(checker, view)
    if owner is not None:
        return owner.raw_span


def separate(left, right):
    if not left or not right or left.root is None or right.root is None:
        return False
    return left.root is not right.root or left.end <= right.start or right.end <= left.start


def arguments(checker, call):
    """Flag simultaneous raw views, not sequential reads followed by writes."""
    loans = []
    for argument in call.children[1:]:
        mutable = argument.kind == "prefix" and argument.value == "mut"
        view = argument.children[0] if mutable else argument
        ty = view.attrs.get("resolved")
        if ty is None or ty.name != "slice":
            continue
        derived = checker.raw_derived_slice(view)
        span = view_span(checker, view) if derived else None
        if span and span.start == span.end:
            continue
        for prior, raw, writable in loans:
            if (raw or derived) and (writable or mutable) and not separate(prior, span):
                checker.warnings.append(Diagnostic(
                    "W379", "Raw-derived slice may overlap a simultaneous writable loan", argument.token,
                    "Pass disjoint storage or use checked subslices of a single view."))
                return
        loans.append((span, derived, mutable))


def enforce(checker, diagnostics):
    """Promote only unsafe advice after ordinary checking has finished."""
    codes = {"W378": "E378", "W379": "E379"}
    if diagnostics or not getattr(checker, "warnings", None):
        return diagnostics
    errors = [Diagnostic(codes[d.code], d.message, d.token, d.hint)
              for d in checker.warnings if d.code in codes]
    checker.warnings = [d for d in checker.warnings if d.code not in codes]
    return in_source_order(errors)
