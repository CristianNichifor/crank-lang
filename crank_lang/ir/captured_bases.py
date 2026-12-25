"""Read the view that an index or range starts from before an index expression can replace it.

`b.rows[2][next(mut b)]` reads its operands left to right (SPEC.md "Evaluation and
cleanup"). A backend emits the base of an index as a place, which it reads after the
index, so a call that replaces b.rows would let the element come from the new view, with
the bounds of the old one. The checker refuses such a write (E172) unless the view shows
static bytes. For those programs this pass turns the view into a range over all of it,
which is a value of its own: `(b.rows[..])[2][next(mut b)]`.

A range captures its base itself. Only the end that an open one leaves out is read later;
base_first tells the backends to take it from the captured base.
"""
from crank_lang.frontend.error_handlers import nodes_of
from crank_lang.frontend.frontend import Node, Ty

_PLACES = frozenset({"member", "index", "enum_borrow", "deref"})


def _root(node):
    while node.kind in _PLACES or node.kind in {"slice", "prefix"}: node = node.children[0]
    return node.attrs.get("binding") if node.kind == "name" else None


def _replaces(operands, root):
    """Whether a call in one of these operands gets the local root, or a part of it, as mut or by move."""
    return any(node.kind == "prefix" and node.value in {"mut", "move"} and _root(node) == root for node in nodes_of(operands))


def capture_bases(ir):
    for function in ir.functions.values():
        for node in nodes_of(function):
            if node.kind != "index" and node.kind != "slice": continue
            later = node.children[1:]
            if all(operand.kind in {"literal", "name", "member"} for operand in later): continue
            root = _root(node.children[0])
            if root is None or not _replaces(later, root): continue
            if node.kind == "slice":
                if node.attrs.get("open_end"): node.attrs["base_first"] = True
                continue
            holder, view = node, node.children[0]
            while view.kind in _PLACES and view.attrs["resolved"].name != "slice": holder, view = view, view.children[0]
            if view.kind not in _PLACES: continue  # a local, which no call replaces, or a value already
            bounds = [Node("literal", view.token, 0, attrs={"resolved": Ty("usize")}) for _ in range(2)]
            holder.children[0] = Node("slice", view.token, children=[view, *bounds],
                                      attrs={"resolved": view.attrs["resolved"], "base_first": True})
