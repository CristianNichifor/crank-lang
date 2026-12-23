"""One operand listing per function body for the replays of one read-only pass.

`pass_verify.structural` hands one unchanged program to several independent
replays. Each used to walk every body to find the nodes it checks. They now
read one listing. It holds node identities in walk order and no conclusion, so
every replay still reads kinds, types and attributes from the IR itself.

An instance must not outlive the pass that made it. Nothing may rewrite the
program while it is in use, and it is never stored on the IR.
"""
from crank_lang.ir.pass_verify import nodes


class SharedBodies:
    __slots__ = ("_listed",)

    def __init__(self):
        self._listed = {}

    def of(self, fn):
        """The nodes of `pass_verify.nodes(fn.children)`, in its order."""
        entry = self._listed.get(id(fn))
        # The entry keeps its function, so the id cannot name another one.
        if entry is None or entry[0] is not fn:
            entry = self._listed[id(fn)] = fn, tuple(nodes(fn.children))
        return entry[1]
