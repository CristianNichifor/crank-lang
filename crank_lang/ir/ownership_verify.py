"""Read-only replay of affine transfers in bound concrete IR."""

from crank_lang.frontend.error_handlers import diverges, endless
from crank_lang.frontend.frontend import Ty, expression_children
from crank_lang.ir.pass_verify import failure, nodes
from crank_lang.semantics.ownership import affine, owns


_CONSUMING_INTRINSICS = {"buffer.push": 1, "buffer.replace": 2, "byte_builder.into_bytes": 0}
_CLOSE_INTRINSICS = frozenset({"host_file_close", "host_net_close", "host_net_grant_close"})


def verify_moves(ir, stage):
    """Check affine transfer sites and uses across structured control flow."""
    types, seen = {}, {}

    def affine_type(ty):
        # Most uses share one type object. An entry keeps its object, so the
        # id stays taken, and equal types still meet in the structural table.
        entry = seen.get(id(ty))
        if entry is not None and entry[0] is ty:
            return entry[1]
        if not isinstance(ty, Ty):
            return False
        answer = types.get(ty)
        if answer is None:
            answer = types[ty] = affine(ty, ir.records)
        seen[id(ty)] = ty, answer
        return answer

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
    required, handles = set(), set()
    if ir.must_consume:
        for key in affine_bindings:
            name = contained_record(ir.binding_info[key]["type"])
            if name in ir.must_consume:
                required.add(key)
            if name in ir.must_close:
                handles.add(key)
    transfers = {}
    for name, function in ir.functions.items():
        if name in ir.imported:
            continue
        Replay(ir, stage, name, affine_type, affine_bindings, owners, cleanup, required, handles,
               transfers).function(function)


class Loop:
    __slots__ = ("label", "live", "unavailable", "visible", "exits")

    def __init__(self, label, live, unavailable, visible):
        self.label, self.live, self.unavailable, self.visible, self.exits = label, live, unavailable, visible, []


class Replay:
    def __init__(self, ir, stage, name, affine_type, affine_bindings, owners, cleanup, required, handles,
                 transfers=None):
        self.ir, self.stage, self.name = ir, stage, name
        self.affine_type, self.affine, self.owners = affine_type, affine_bindings, owners
        self.borrowed = set()
        # Earlier operands of the calls being replayed, innermost last.
        self.protected = []
        # Which parameters of a declared callee take ownership, by callee name.
        self.transfers = {} if transfers is None else transfers
        self.cleanup = cleanup
        self.transferred = set()
        self.required, self.handles = required, handles
        self.live = set()
        self.handed = frozenset()  # what the deferred calls of the open blocks take
        # (label, unconsumed owners, unavailable and visible bindings at the head, exits) of each open loop.
        self.loops = []
        self.pending = False

    def obligation(self, ty, *, error=False):
        required = self.ir.must_close if error else self.ir.must_consume
        if not required:
            return False
        while ty and ty.name not in {"slice", "ref"} and ty.size != "id":
            if ty.name in required:
                return True
            ty = ty.elem
        return False

    def discharge(self, node, *, outside=(), error=False):
        # Do not let an inserted drop discharge a source-level obligation.
        outstanding = self.live.intersection(self.handles) if error else self.live
        if outstanding.difference(outside) or error and self.pending:
            reason = "typed-error exit abandons a handle" if error else "normal exit leaves an unconsumed owner"
            self.reject(node, f"MustConsume: {reason}")

    def check_join(self, node, other, visible):
        # Keep explicit transfers separate from last-use drops. A drop in
        # only one arm may otherwise hide a one-sided move in the other.
        if (self.transferred ^ other) & visible:
            self.reject(node, "Cleanup owner moved on only one path")

    def next_iteration(self, node, loop, unavailable):
        if (unavailable - loop.unavailable) & loop.visible:
            self.reject(node, "an outer affine binding is consumed before the next iteration of a loop")
        self.filled(node, loop, unavailable)

    def filled(self, node, loop, unavailable):
        # The emitters decide statically whether a Cleanup owner is gone, also at the head of a loop.
        if (loop.unavailable - unavailable) & loop.visible & self.cleanup:
            self.reject(node, "a Cleanup owner moved before a loop holds a value where the loop goes on or is left")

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
        self.live = (arguments & self.required) - self.borrowed
        if self.block(function.children, set(), set(), set(), arguments) is not None:
            self.discharge(function)

    def expression(self, node, unavailable, deferred, repeated, *, consume=False):
        kind = node.kind
        if kind == "name":
            # Never a temporary: the most frequent operand is answered first.
            identity = node.attrs.get("binding")
            if identity in unavailable:
                self.reject(node, f"affine binding {node.value!r} used after a move or cleanup")
            if consume and identity in self.affine:
                self.reject(node, f"transfer of affine binding {node.value!r} requires an explicit move")
            return
        if kind == "literal" and not node.children and not node.attrs.get("fields"):
            return
        if (not consume and self.ir.must_consume and
                (kind in {"call", "record", "array", "variant"} or kind == "prefix" and node.value == "try"
                 or kind == "binary" and node.value == "catch") and self.obligation(node.attrs.get("resolved"))):
            self.reject(node, "MustConsume: temporary has no consuming destination")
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
            before = self.live.copy()
            self.expression(right, conditional, deferred, repeated, consume=catch and self.affine_value(right))
            if (conditional - unavailable) & self.cleanup:
                self.reject(node, "Cleanup owner moved only in a conditional operand")
            if before != self.live:
                self.reject(node, "MustConsume: conditional operand consumes only one path")
            unavailable.update(conditional)
            return
        if kind == "call":
            name, args = self.ir.call_parts(node)
            pending = self.pending
            protected = self.protected
            earlier = len(protected)
            for child, takes_ownership in self.call_operands(node, name, args):
                self.expression(child, unavailable, deferred, repeated, consume=takes_ownership)
                if takes_ownership and self.obligation(child.attrs.get("resolved"), error=True):
                    self.pending = True
                # A later transfer searches this operand. Most calls move nothing.
                protected.append(child)
            self.pending = pending
            del protected[earlier:]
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
            pending = self.pending
            for child, target in self.constructor_operands(node):
                self.expression(child, unavailable, deferred, repeated, consume=self.affine_type(target))
                if self.obligation(target, error=True):
                    self.pending = True
            self.pending = pending
            return
        for child in expression_children(node):
            transfer = kind == "prefix" and node.value == "try" and self.affine_value(child)
            self.expression(child, unavailable, deferred, repeated, consume=transfer)

        if kind == "prefix" and node.value == "try":
            self.discharge(node, error=True)

    def transfer(self, operand, unavailable, deferred, repeated, operation):
        identity = operand.attrs["binding"]
        if identity in self.borrowed:
            self.reject(operand, f"{operation} does not target an owned binding ({operand.value!r})")
        if identity in deferred:
            self.reject(operand, f"{operation} invalidates a deferred use of {operand.value!r}")
        if identity in repeated:
            self.reject(operand, f"{operation} consumes outer affine binding {operand.value!r} in a loop")
        if self.protected and identity in self.affine and any(
                n.kind == "name" and n.attrs.get("binding") == identity for n in nodes(self.protected)):
            self.reject(operand, f"{operation} invalidates an earlier argument using {operand.value!r}")
        if identity in self.cleanup:
            self.transferred.add(identity)
        self.live.discard(identity)
        unavailable.add(identity)

    def replace_local(self, node, unavailable, deferred):
        """A mut local gets another owner: its value may be used, or moved, by the right side only."""
        target, value = node.children
        identity = target.attrs.get("binding")
        if identity not in self.affine or identity in self.borrowed or node.value != "=":
            self.reject(node, f"replacement does not target an owned binding ({target.value!r})")
        self.expression(value, unavailable, deferred, frozenset(), consume=self.affine_value(value))
        if identity in self.live:
            self.reject(node, "MustConsume: ignored result or overwritten owner")
        if identity in self.handed:
            # An exit before this may have forgotten the owner for good: the emitters would not destroy it here.
            self.reject(node, f"replacement of {target.value!r}, which a deferred call takes")
        if identity in self.required:
            self.live.add(identity)
        self.transferred.discard(identity)
        unavailable.discard(identity)

    def call_operands(self, node, name, args):
        modes = self.transfers.get(name)
        if modes is None:
            function = self.ir.functions.get(name) or self.ir.foreign_functions.get(name)
            if function is None:
                consumed = _CONSUMING_INTRINSICS.get(name)
                return [(argument, index == consumed) for index, argument in enumerate(expression_children(node))]
            # The declaration is the same at every call of this replay.
            modes = self.transfers[name] = tuple(
                not (param.attrs.get("readonly") or param.attrs.get("mutable")) and self.affine_type(param.attrs["type"])
                for param in function.attrs["params"])
        return zip(args, modes)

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

    def left_payloads(self, scrutinee, chain):
        """After the arms of a match, an arm that took the payload meets one that left an owner.

        The emitters stop tracking a Cleanup owner where it is taken, so the take must say
        that the scrutinee still holds an owner on another path.
        """
        def reads(node, kind):
            return node.kind == kind and node.children[0].value == scrutinee.value

        variants = self.ir.records[scrutinee.attrs["resolved"].name].children
        rest, takes, left = set(range(1, len(variants) + 1)), [], False
        while chain is not None:
            chain = [node for node in chain if node.kind != "drop"]  # the last-use drop of the scrutinee itself
            test = chain[0].children[0] if len(chain) == 1 and chain[0].kind == "if" else None
            tags = {n.attrs["tag"] for n in nodes([test]) if reads(n, "enum_is")} if test is not None else ()
            arm, chain = (chain[0].attrs["body"], chain[0].attrs["else"]) if tags else (chain, None)
            if not diverges(arm):
                first = arm[0].children[0] if arm and arm[0].children else None
                if first is not None and reads(first, "enum_take"):
                    takes.append(first)
                else:
                    payloads = (variants[tag - 1].attrs.get("type") for tag in tags or rest)
                    left = left or any(ty is not None and owns(ty, self.ir.records) for ty in payloads)
            rest.difference_update(tags)
        for take in takes:
            if left and not take.attrs.get("payload_left"):
                self.reject(take, "a match arm leaves an owned payload that nothing destroys")

    def block(self, body, unavailable, deferred, repeated, outer):
        handed = self.handed
        try:
            return self.statements(body, unavailable, deferred, repeated, outer)
        finally:
            self.handed = handed

    def statements(self, body, unavailable, deferred, repeated, outer):
        unavailable, deferred = set(unavailable), set(deferred)
        declared, deferred_transfers = set(), set()
        initial = self.live.copy()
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
                deferred_transfers.update(transfers)
                self.handed = self.handed | transfers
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
                before, transferred = self.live.copy(), self.transferred.copy()
                loop = Loop(node.attrs.get("label"), before, frozenset(unavailable), visible)
                self.loops.append(loop)
                end = self.block(node.attrs["body"], unavailable, deferred, loop_owners, visible | iterator)
                self.loops.pop()
                if end is not None:
                    self.next_iteration(node, loop, end)
                # The loop ends at its head or at a break. What a return
                # inside it moved is gone only on that path.
                self.transferred = transferred
                exits = loop.exits if endless(node) else [(set(), before), *loop.exits]
                if not exits:
                    return None
                self.live = exits[0][1]
                if any(live != self.live for _, live in exits):
                    self.reject(node, "MustConsume: loop exits leave inconsistent obligations")
                unavailable = unavailable.union(*(moved for moved, _ in exits))
                continue
            if kind == "assign" and node.attrs.get("replaces_owner") and node.children[0].kind == "name":
                self.replace_local(node, unavailable, deferred)
                continue
            if kind in {"expr", "assign"} and self.obligation(node.children[0].attrs.get("resolved")):
                self.reject(node, "MustConsume: ignored result or overwritten owner")
            # A statement of the body may be the last one before the loop is
            # left, so where control goes next decides (next_iteration).
            for index, child in enumerate(expression_children(node)):
                consumes = (kind == "return" and self.affine_type(self.return_type)
                            or kind in {"expr", "with", "destructure"}
                            or kind == "bind" and not node.attrs.get("borrow_alias")
                            or kind == "assign" and index == 1 and node.attrs.get("replaces_owner"))
                self.expression(child, unavailable, deferred, frozenset(), consume=consumes and self.affine_value(child))
            if kind == "return":
                failure = bool(node.children and node.children[0].kind == "call"
                               and self.ir.call_parts(node.children[0])[0] == "fail")
                self.discharge(node, error=failure)
                return None
            if kind in {"break", "continue"}:
                for loop in reversed(self.loops):
                    if node.value is None or loop.label == node.value:
                        self.discharge(node, outside=loop.live)
                        if kind == "continue":
                            self.next_iteration(node, loop, unavailable)
                        else:
                            moved = (unavailable - loop.unavailable) & loop.visible
                            if moved & self.cleanup:
                                self.reject(node, "Cleanup owner moved before a break")
                            self.filled(node, loop, unavailable)
                            loop.exits.append((moved, self.live & loop.live))
                        break
                return None
            if kind == "bind" and identity in self.affine:
                declared.add(identity)
                if node.attrs.get("borrow_alias"):
                    self.borrowed.add(identity)
                elif str(node.value).startswith("@match_"):
                    if identity in self.cleanup: self.left_payloads(node, body[1:])
                    if any(self.obligation(ty) for ty in node.attrs.get("unbound_payloads", ())):
                        self.reject(node, "MustConsume: unbound match payload")
                elif identity in self.required:
                    self.live.add(identity)
            elif kind == "destructure":
                if any(self.obligation(ty) for _, _, _, dropped in node.children[0].attrs.get("layouts", ()) for _, ty, _ in dropped):
                    self.reject(node, "MustConsume: a pattern drops a field")
                self.live.update(b.attrs.get("binding") for b in node.attrs["bindings"]
                                 if b.attrs.get("binding") in self.required)
                declared.update(binding.attrs.get("binding") for binding in node.attrs["bindings"]
                                if binding.attrs.get("binding") in self.affine)
            elif kind in {"with", "unsafe", "if"}:
                visible = outer | declared
                before = self.transferred.copy()
                incoming = self.live.copy()
                if node.attrs.get("catch_handler"):
                    # On the failure path there is no success payload to consume.
                    guard = node.children[0]
                    if guard.kind != "enum_is" or not guard.children or guard.children[0].value != node.attrs["catch_handler"]:
                        self.reject(node, "catch does not test the held result")
                    self.live.discard(guard.children[0].attrs.get("binding"))
                yes = self.block(node.attrs["body"], unavailable, deferred, repeated, visible)
                unconditional = kind != "if" or node.attrs.get("match_scope") and not node.attrs.get("range_scope")
                if unconditional:
                    if yes is None:
                        return None
                    unavailable = yes
                    continue
                yes_live = self.live
                self.live = incoming
                yes_transfers = self.transferred
                self.transferred = before
                no = self.block(node.attrs["else"], unavailable, deferred, repeated, visible)
                # An arm that leaves has no say after the branch, here as in
                # the emitters (backend_cleanup.owners_after): what it moved
                # is still owned on the path that goes on.
                if yes is not None and no is not None:
                    self.check_join(node, yes_transfers, visible)
                elif no is None:
                    self.transferred = yes_transfers
                if yes is not None and no is not None and yes_live != self.live:
                    self.reject(node, "MustConsume: branch leaves inconsistent obligations")
                if no is None:
                    self.live = yes_live
                if yes is None and no is None:
                    return None
                unavailable = (yes or set()) | (no or set())
        if body and self.required:
            if diverges(body):
                return None
            self.discharge(body[-1], outside=initial)
        return (unavailable | deferred_transfers) - declared
