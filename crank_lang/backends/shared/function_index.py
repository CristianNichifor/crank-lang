"""One walk of a finalized function body, for the scans an emitter makes before it.

An emitter asks several questions of the same lowered body in a row: whose
address is taken, which slice descriptors are stable, where fixed arena storage
is bound. Each used to walk every node. A FunctionIndex keeps the few nodes
those questions look at, in the order the separate walks met them, so sets,
dicts and generated names built from it are filled in the same order.

An index is a snapshot. It belongs to the caller that built it, describes the
body as it was then and is never stored on a node, a program or a module: IR may
be rewritten between passes, and an answer from an older body could drop a check.
Build it just before the first question and let it go after the last one.
"""
from crank_lang.semantics.liveness import expression_children

_PLACE_PREFIXES = frozenset({"mut", "move", "ref"})


class FunctionIndex:
    """What one walk of `fn` found, each list in walk order.

    uses: the calls, `mut`/`move`/`ref` prefixes and raw pointer casts.
    binds: the bind statements.
    differences: False only when no `name - name` appears anywhere below `fn`,
        the callee and type operands of its calls included."""
    __slots__ = ("fn", "uses", "binds", "differences")

    def __init__(self, fn):
        self.fn = fn
        self.uses = uses = []
        self.binds = binds = []
        differences = False
        pending = list(fn.children)
        pop, extend = pending.pop, pending.extend
        while pending:
            node = pop()
            kind, attrs, children = node.kind, node.attrs, node.children
            if kind == "call":
                uses.append(node)
                operands = expression_children(node)
                # The callee and a type operand are no runtime operands. One that is
                # more than a leaf is not looked into, so it may hold a difference.
                if not differences and (children[0].children or len(operands) < len(children) - 1
                                        and any(child.children for child in children)):
                    differences = True
                children = operands
            else:
                if kind == "bind":
                    binds.append(node)
                elif kind == "prefix":
                    if node.value in _PLACE_PREFIXES: uses.append(node)
                elif kind == "binary":
                    if (node.value == "-" and len(children) == 2
                            and children[0].kind == "name" and children[1].kind == "name"):
                        differences = True
                elif kind == "cast" and "raw_source" in attrs:
                    uses.append(node)
                if "fields" in attrs: children = expression_children(node)
            if children: extend(children)
            if "body" in attrs: extend(attrs["body"])
            if "else" in attrs: extend(attrs["else"])
        self.differences = differences


def index_for(fn, index=None):
    """`index` when it describes this very function node, otherwise a new one."""
    return index if index is not None and index.fn is fn else FunctionIndex(fn)
