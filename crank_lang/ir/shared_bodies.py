"""One operand listing per function body for the replays of one read-only pass.

`pass_verify.structural` hands one unchanged program to several independent
replays. Each used to walk every body to find the nodes it checks. They now
read one listing. It holds node identities in walk order and no conclusion, so
every replay still reads kinds, types and attributes from the IR itself.

An instance must not outlive the pass that made it. Nothing may rewrite the
program while it is in use, and it is never stored on the IR.
"""
from crank_lang.frontend.frontend import expression_children


def listing(body):
    """The nodes of `pass_verify.nodes(body)`, in its order.

    Operands must be a sequence even when there are none. The place and range
    replays always required that of the bodies they walked themselves.
    """
    found = []
    pending = list(reversed(body))
    pop, extend, add = pending.pop, pending.extend, found.append
    while pending:
        node = pop()
        add(node)
        attrs = node.attrs
        if "arms" in attrs:
            extend(reversed(attrs["arms"]))
        if "else" in attrs:
            extend(reversed(attrs["else"]))
        if "body" in attrs:
            extend(reversed(attrs["body"]))
        operands = expression_children(node) if node.kind == "call" or "fields" in attrs else node.children
        if operands or type(operands) is not list:
            extend(reversed(operands))
    return tuple(found)


class SharedBodies:
    __slots__ = ("_listed",)

    def __init__(self):
        self._listed = {}

    def of(self, fn):
        """The listing of this body, made at the first request of the pass."""
        entry = self._listed.get(id(fn))
        # The entry keeps its function, so the id cannot name another one.
        if entry is None or entry[0] is not fn:
            entry = self._listed[id(fn)] = fn, listing(fn.children)
        return entry[1]
