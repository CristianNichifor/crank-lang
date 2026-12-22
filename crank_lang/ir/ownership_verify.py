"""Read-only replay of affine transfers in bound concrete IR."""

from crank_lang.frontend.frontend import Ty, expression_children
from crank_lang.ir.pass_verify import failure, nodes
from crank_lang.semantics.ownership import affine, owns


_CONSUMING_INTRINSICS = {"buffer.push": 1, "buffer.replace": 2, "byte_builder.into_bytes": 0}
_CLOSE_INTRINSICS = frozenset({"host_file_close", "host_net_close", "host_net_grant_close"})


def verify_moves(ir, stage):
    """Check affine transfer sites and uses across structured control flow."""
    types = {}

    def affine_type(ty):
        if not isinstance(ty, Ty):
            return False
        if ty not in types:
            types[ty] = affine(ty, ir.records)
        return types[ty]

    affine_bindings = {identity for identity, binding in ir.binding_info.items() if affine_type(binding["type"])}
    owners = {identity for identity in affine_bindings if owns(ir.binding_info[identity]["type"], ir.records)}
    # A Cleanup implementation must run exactly once. Unlike buffers, these
    # owners cannot use an empty descriptor to represent a conditional move.
    # Propagate the obligation through concrete containers and record fields.
    cleanup_types = {name for name, record in ir.records.items() if record.attrs.get("drop")}

    def contained_record(ty):
        while ty and ty.name not in {"slice", "ref"} and ty.size != "id":
            if ty.name in ir.records:
                return ty.name
            ty = ty.elem
        return None

    cleanup = set()
    if cleanup_types:
        parents = {}
        for name, record in ir.records.items():
            for field in record.children:
                child = contained_record(field.attrs.get("type"))
                if child is not None:
                    parents.setdefault(child, set()).add(name)
        pending = list(cleanup_types)
        while pending:
            for parent in parents.get(pending.pop(), ()):
                if parent not in cleanup_types:
                    pending.append(parent)
                    cleanup_types.add(parent)
        cleanup = {key for key in owners if contained_record(ir.binding_info[key]["type"]) in cleanup_types}
    for name, function in ir.functions.items():
        if name in ir.imported:
            continue
        Replay(ir, stage, name, affine_type, affine_bindings, owners, cleanup).function(function)


class Replay:
    def __init__(self, ir, stage, name, affine_type, affine_bindings, owners, cleanup):
        self.ir, self.stage, self.name = ir, stage, name
        self.affine_type, self.affine, self.owners = affine_type, affine_bindings, owners
        self.borrowed = set()
        self.protected = set()
        self.cleanup = cleanup
        self.transferred = set()

    def check_join(self, node, other, visible):
        # Keep explicit transfers separate from last-use drops. A drop in
        # only one arm may otherwise hide a one-sided move in the other.
        if (self.transferred ^ other) & visible:
            self.reject(node, "Cleanup owner moved on only one path")

    def affine_value(self, node):
        return node.attrs.get("binding") in self.affine if node.kind == "name" else self.affine_type(node.attrs.get("resolved"))

    def reject(self, node, reason):
        failure(self.stage, self.name, node, reason)

    def function(self, function):
        parameters = function.attrs["params"]
        self.return_type = function.attrs["return"]
        for param in parameters:
            if param.attrs.get("mutable") or param.attrs.get("readonly"):
                self.borrowed.add(param.attrs.get("binding"))
        arguments = {param.attrs.get("binding") for param in parameters} & self.affine
        self.block(function.children, set(), set(), set(), arguments)

    def expression(self, node, unavailable, deferred, repeated, *, consume=False):
        kind = node.kind
        if kind == "name":
            identity = node.attrs.get("binding")
            if identity in unavailable:
                self.reject(node, f"affine binding {node.value!r} used after a move or cleanup")
            if consume and identity in self.affine:
                self.reject(node, f"transfer of affine binding {node.value!r} requires an explicit move")
            return
        if kind == "prefix" and node.value == "move":
            operand = node.children[0]
            self.expression(operand, unavailable, deferred, repeated)
            if not self.affine_value(operand):
                return
            identity = operand.attrs.get("binding")
            if operand.kind != "name" or identity not in self.affine:
                self.reject(node, f"move does not target an owned binding ({operand.value!r})")
            if not consume:
                self.reject(node, f"move of affine binding {operand.value!r} has no consuming destination")
            self.transfer(operand, unavailable, deferred, repeated, "move")
            return
        if consume and kind in {"member", "index", "deref", "enum_borrow"} and self.affine_value(node):
            self.reject(node, "a borrowed projection cannot supply an affine transfer")
        if kind == "binary" and node.value in {"and", "or", "catch"}:
            left, right = node.children
            catch = node.value == "catch"
            self.expression(left, unavailable, deferred, repeated, consume=catch and self.affine_value(left))
            conditional = unavailable.copy()
            self.expression(right, conditional, deferred, repeated, consume=catch and self.affine_value(right))
            if (conditional - unavailable) & self.cleanup:
                self.reject(node, "Cleanup owner moved only in a conditional operand")
            unavailable.update(conditional)
            return
        if kind == "call":
            name, args = self.ir.call_parts(node)
            previous = self.protected
            self.protected = previous.copy()
            for child, takes_ownership in self.call_operands(node, name, args):
                self.expression(child, unavailable, deferred, repeated, consume=takes_ownership)
                self.protected.update(n.attrs.get("binding") for n in nodes([child])
                                      if n.kind == "name" and n.attrs.get("binding") in self.affine)
            self.protected = previous
            if name in _CLOSE_INTRINSICS:
                # These reserved primitives receive the descriptor projection,
                # but the checker considers the enclosing handle consumed.
                handles = {child.attrs["binding"]: child for child in nodes(args)
                           if child.kind == "name" and child.attrs.get("binding") in self.affine}
                for handle in handles.values():
                    self.transfer(handle, unavailable, deferred, repeated, "close")
            return
        if kind == "enum_take" and node.attrs.get("tag") == "value":
            held = node.children[0]
            self.expression(held, unavailable, deferred, repeated)
            if held.attrs.get("binding") in self.affine:
                self.transfer(held, unavailable, deferred, repeated, "take success payload")
            return
        if kind in {"record", "array", "variant"}:
            for child, target in self.constructor_operands(node):
                self.expression(child, unavailable, deferred, repeated, consume=self.affine_type(target))
            return
        for child in expression_children(node):
            transfer = kind == "prefix" and node.value == "try" and self.affine_value(child)
            self.expression(child, unavailable, deferred, repeated, consume=transfer)

    def transfer(self, operand, unavailable, deferred, repeated, operation):
        identity = operand.attrs["binding"]
        if identity in self.borrowed:
            self.reject(operand, f"{operation} does not target an owned binding ({operand.value!r})")
        if identity in deferred:
            self.reject(operand, f"{operation} invalidates a deferred use of {operand.value!r}")
        if identity in repeated:
            self.reject(operand, f"{operation} consumes outer affine binding {operand.value!r} in a loop")
        if identity in self.protected:
            self.reject(operand, f"{operation} invalidates an earlier argument using {operand.value!r}")
        if identity in self.cleanup:
            self.transferred.add(identity)
        unavailable.add(identity)

    def call_operands(self, node, name, args):
        function = self.ir.functions.get(name) or self.ir.foreign_functions.get(name)
        if function is not None:
            for param, argument in zip(function.attrs["params"], args):
                transfers = not (param.attrs.get("readonly") or param.attrs.get("mutable"))
                yield argument, transfers and self.affine_type(param.attrs["type"])
            return
        for index, argument in enumerate(expression_children(node)):
            yield argument, index == _CONSUMING_INTRINSICS.get(name)

    def constructor_operands(self, node):
        ty = node.attrs["resolved"]
        if node.kind == "array":
            for child in node.children:
                yield child, ty.elem
        elif node.kind == "variant":
            record = self.ir.records[ty.name]
            payload = record.children[node.attrs["tag"] - 1].attrs["type"]
            for child in node.children:
                yield child, payload
        else:
            fields = {field.value: field.attrs["type"] for field in self.ir.records[ty.name].children}
            for label, child in node.attrs["fields"].items():
                yield child, fields[label]

    def block(self, body, unavailable, deferred, repeated, outer):
        unavailable, deferred = set(unavailable), set(deferred)
        declared, deferred_transfers = set(), set()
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
                on_exit = unavailable.copy()
                self.expression(node.children[0], on_exit, deferred, repeated)
                transfers = on_exit - unavailable
                if transfers & self.owners:
                    self.reject(node, "a deferred call may borrow owning storage but cannot consume it")
                deferred_transfers.update(transfers)
                deferred.update(child.attrs.get("binding") for child in nodes(node.children)
                                if child.kind == "name" and child.attrs.get("binding") in self.affine)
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
            for index, child in enumerate(expression_children(node)):
                consumes = (kind == "return" and self.affine_type(self.return_type)
                            or kind in {"expr", "with", "destructure"}
                            or kind == "bind" and not node.attrs.get("borrow_alias")
                            or kind == "assign" and index == 1 and node.attrs.get("replaces_owner"))
                self.expression(child, unavailable, deferred, repeated, consume=consumes and self.affine_value(child))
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
                before = self.transferred.copy()
                yes = self.block(node.attrs["body"], unavailable, deferred, repeated, visible)
                unconditional = kind != "if" or node.attrs.get("match_scope") and not node.attrs.get("range_scope")
                if unconditional:
                    if yes is None:
                        return None
                    unavailable = yes
                    continue
                yes_transfers = self.transferred
                self.transferred = before
                no = self.block(node.attrs["else"], unavailable, deferred, repeated, visible)
                # Compare even a returning arm. The emitters track Cleanup
                # state statically, including edges ending in early returns.
                self.check_join(node, yes_transfers, visible)
                if yes is None and no is None:
                    return None
                unavailable = (yes or set()) | (no or set())
        return (unavailable | deferred_transfers) - declared
