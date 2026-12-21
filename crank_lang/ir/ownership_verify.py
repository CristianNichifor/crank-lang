"""Read-only replay of explicit affine transfers in bound concrete IR."""

from crank_lang.frontend.frontend import expression_children
from crank_lang.ir.pass_verify import failure, nodes
from crank_lang.semantics.ownership import affine, owns


def verify_moves(ir, stage):
    """Check explicit moves and drops across structured source control flow.

    The frontend still checks implicit consumption, origin paths and alias
    disjointness. This replay uses concrete binding identities and follows
    reachable continuations, without reusing the frontend's ownership state.
    """
    storage = {}
    for identity, binding in ir.binding_info.items():
        ty = binding["type"]
        if ty not in storage:
            storage[ty] = affine(ty, ir.records), owns(ty, ir.records)
    affine_bindings = {identity for identity, binding in ir.binding_info.items() if storage[binding["type"]][0]}
    if not affine_bindings:
        return
    owners = {identity for identity, binding in ir.binding_info.items() if storage[binding["type"]][1]}
    for name, function in ir.functions.items():
        if name in ir.imported:
            continue
        Replay(stage, name, affine_bindings, owners).function(function)


class Replay:
    def __init__(self, stage, name, affine_bindings, owners):
        self.stage, self.name = stage, name
        self.affine = affine_bindings
        self.owners = owners
        self.borrowed = set()

    def reject(self, node, reason):
        failure(self.stage, self.name, node, reason)

    def function(self, function):
        parameters = function.attrs["params"]
        for param in parameters:
            if param.attrs.get("mutable") or param.attrs.get("readonly"):
                self.borrowed.add(param.attrs.get("binding"))
        arguments = {param.attrs.get("binding") for param in parameters} & self.affine
        self.block(function.children, set(), set(), set(), arguments)

    def expression(self, node, unavailable, deferred, repeated):
        if node.kind == "name":
            identity = node.attrs.get("binding")
            if identity in unavailable:
                self.reject(node, f"affine binding {node.value!r} used after a move or cleanup")
            return
        if node.kind == "prefix" and node.value == "move":
            operand = node.children[0]
            self.expression(operand, unavailable, deferred, repeated)
            identity = operand.attrs.get("binding")
            if identity not in self.affine:
                return
            if operand.kind != "name" or identity in self.borrowed:
                self.reject(node, f"move does not target an owned binding ({operand.value!r})")
            if identity in deferred:
                self.reject(node, f"move invalidates a deferred use of {operand.value!r}")
            if identity in repeated:
                self.reject(node, f"move consumes outer affine binding {operand.value!r} in a loop")
            unavailable.add(identity)
            return
        if node.kind == "binary" and node.value in {"and", "or", "catch"}:
            left, right = node.children
            self.expression(left, unavailable, deferred, repeated)
            conditional = unavailable.copy()
            self.expression(right, conditional, deferred, repeated)
            unavailable.update(conditional)
            return
        for child in expression_children(node):
            self.expression(child, unavailable, deferred, repeated)

    def block(self, body, unavailable, deferred, repeated, outer):
        unavailable, deferred = set(unavailable), set(deferred)
        declared = set()
        for node in body:
            kind = node.kind
            identity = node.attrs.get("binding")
            if kind == "drop":
                if identity not in self.owners or identity in self.borrowed:
                    self.reject(node, f"cleanup targets storage without an owner ({node.value!r})")
                if identity in deferred:
                    self.reject(node, f"cleanup invalidates a deferred use of {node.value!r}")
                # Last-use drops may follow moves. They are inert for the
                # moved path and still release a live owner on another path.
                unavailable.add(identity)
                continue
            if kind == "defer":
                self.expression(node.children[0], unavailable.copy(), deferred, repeated)
                deferred.update(child.attrs.get("binding") for child in nodes(node.children)
                                if child.kind == "name" and child.attrs.get("binding") in self.owners)
                continue
            if kind in {"for", "while"}:
                # The iteration expression and body cannot consume a binding
                # that survives a backedge. Bindings declared by the body start
                # afresh on each iteration, including the for-loop element.
                visible = outer | declared
                loop_owners = repeated | visible
                for child in expression_children(node):
                    self.expression(child, unavailable.copy(), deferred, loop_owners)
                iterator = {identity} if identity in self.affine else set()
                if iterator and (node.attrs.get("mutable") or node.attrs.get("borrow_alias")):
                    self.borrowed.update(iterator)
                self.block(node.attrs["body"], unavailable, deferred, loop_owners, visible | iterator)
                continue
            for child in expression_children(node):
                self.expression(child, unavailable, deferred, repeated)
            if kind in {"return", "break", "continue"}:
                return None
            if kind == "bind" and identity in self.affine:
                declared.add(identity)
                if node.attrs.get("borrow_alias"):
                    self.borrowed.add(identity)
            elif kind == "destructure":
                declared.update(binding.attrs.get("binding") for binding in node.attrs["bindings"]
                                if binding.attrs.get("binding") in self.affine)
            elif kind in {"with", "unsafe", "if"}:
                visible = outer | declared
                yes = self.block(node.attrs["body"], unavailable, deferred, repeated, visible)
                unconditional = kind != "if" or node.attrs.get("match_scope") and not node.attrs.get("range_scope")
                if unconditional:
                    if yes is None:
                        return None
                    unavailable = yes
                    continue
                no = self.block(node.attrs["else"], unavailable, deferred, repeated, visible)
                if yes is None and no is None:
                    return None
                unavailable = (yes or set()) | (no or set())
        return unavailable - declared
