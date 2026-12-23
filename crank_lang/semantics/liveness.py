"""Lexical binding identities and conservative structured control-flow liveness.

IDs distinguish shadowed names. Loop liveness is solved to a fixed point, and
pending deferred expressions remain live through their scope's cleanup boundary.
"""
import hashlib
import json

from crank_lang.frontend.frontend import Node, expression_children
from crank_lang.semantics.ownership import owns


def uses(node, memo=None):
    """Bindings read by `node`. With `memo`, the caller keeps one answer per node.

    `memo` maps id(node) to (node, bindings): holding the node keeps its id from
    being reused while the memo lives. A memoized set is shared, so the caller
    must not change it. Only `live_block` passes one, for a single loop statement.
    """
    if memo is not None:
        known = memo.get(id(node))
        if known is not None:
            return known[1]
    result = set()
    pending = [node]
    pop, extend = pending.pop, pending.extend
    while pending:
        item = pop()
        kind = item.kind
        attrs = item.attrs
        if kind == "name":
            if "binding" in attrs:
                result.add(attrs["binding"])
        if kind == "call":
            extend(expression_children(item))
        else:
            extend(item.children)
            if "fields" in attrs:
                extend(attrs["fields"].values())
    if memo is not None:
        memo[id(node)] = (node, result)
    return result


class Bindings:
    def __init__(self, ir, *, stable=False):
        self.ir = ir
        self.stable = stable
        self.info = {}
        self.env = {}
        self._function_identity = None
        self._stable_prefix = None
        self._local_ordinal = 0
        self._prefix_identities = {}

    @staticmethod
    def _prefix_for_identity(identity):
        def primitive(value):
            if value is None or type(value) is str or type(value) is int:
                return True
            return type(value) is tuple and all(primitive(item) for item in value)

        if type(identity) is not tuple or not primitive(identity):
            raise ValueError("Stable function identity must be a tuple")
        encoded = json.dumps(identity, separators=(",", ":"), ensure_ascii=True).encode("ascii")
        return (1 << 256) | int.from_bytes(hashlib.sha256(encoded).digest(), "big")

    def declare(self, node, ty, kind="local", parameter=None):
        if self._function_identity is not None:
            ordinal = self._local_ordinal
            self._local_ordinal += 1
            if ordinal >= 1 << 32:
                raise OverflowError("Stable function binding ordinal exceeds 32 bits")
            identity = (self._stable_prefix << 32) | ordinal
            if identity in self.info:
                raise RuntimeError("Stable binding identity collides with an existing binding")
        else:
            identity = len(self.info)
            while identity in self.info:
                identity += 1
        node.attrs["binding"] = identity
        binding = {
            "name": node.value,
            "type": ty,
            "kind": kind,
            "parameter": parameter,
            "mutable": node.attrs.get("mutable", False),
            "token": node.token,
        }
        if self._function_identity is not None:
            binding["function_instance_id"] = self._function_identity
            binding["local_ordinal"] = ordinal
        self.info[identity] = binding
        self.env[node.value] = identity
        return identity

    def expression(self, node):
        if node.kind == "name" and node.value != "context" and node.value in self.env:
            node.attrs["binding"] = self.env[node.value]
        for child in expression_children(node):
            self.expression(child)

    def block(self, body):
        outer = dict(self.env)
        for node in body:
            for child in node.children:
                self.expression(child)
            if node.kind == "bind":
                self.declare(node, node.attrs["resolved"])
            elif node.kind == "destructure":
                for binding in node.attrs["bindings"]:
                    self.declare(binding, binding.attrs["resolved"])
            elif node.kind == "for":
                before_loop = dict(self.env)
                self.declare(node, node.children[0].attrs["resolved"].elem, "iteration")
                self.block(node.attrs["body"])
                self.env = before_loop
            else:
                for key in ("body", "else"):
                    if key in node.attrs:
                        self.block(node.attrs[key])
        self.env = outer

    def run(self):
        for function in self.ir.functions.values():
            self.env = {}
            self._local_ordinal = 0
            self._function_identity = None
            self._stable_prefix = None
            if self.stable and "function_instance_id" in function.attrs:
                self._function_identity = function.attrs["function_instance_id"]
                self._stable_prefix = self._prefix_for_identity(self._function_identity)
                previous = self._prefix_identities.get(self._stable_prefix)
                if previous is not None and previous != self._function_identity:
                    raise RuntimeError("Stable function identity hash prefix collision")
                self._prefix_identities[self._stable_prefix] = self._function_identity
            for index, parameter in enumerate(function.attrs["params"]):
                self.declare(parameter, parameter.attrs["type"], "parameter", index)
            self.block(function.children)
        self.ir.binding_info = self.info
        return self.info


def live_block(body, live_out=(), pending_deferred=(), loops=(), _uses=None):
    """`loops` holds (label, live after the loop, live at its head), innermost last.

    `_uses` is private to the loop fixed point below. An outermost loop statement
    makes one memo for `uses`, and every analysis of its body (repeated until the
    head is stable, and again for each inner loop) reads it instead of walking the
    same statements again. The memo ends with that loop statement. Nothing here
    changes what `uses` reads: only the live_* facts are written.
    """
    # Each registration adds only the bindings not already kept by an
    # earlier (or enclosing) defer. A jump before it skips that registration.
    deferred = set(pending_deferred)
    registrations = []
    for node in body:
        if node.kind == "defer":
            added = uses(node, _uses) - deferred
            registrations.append(added)
            deferred.update(added)
    live = set(live_out) | deferred
    for node in reversed(body):
        node.attrs["live_after"] = sorted(live)
        node.attrs["deferred_live"] = sorted(deferred)
        if node.kind == "if":
            yes = live_block(node.attrs["body"], live, deferred, loops, _uses)
            no = live_block(node.attrs["else"], live, deferred, loops, _uses)
            live = yes | no | uses(node, _uses)
        elif node.kind in {"for", "while"}:
            memo = {} if _uses is None else _uses
            iterator_uses = uses(node, memo)
            head = live | iterator_uses
            while True:
                body_live = live_block(node.attrs["body"], head, deferred, (*loops, (node.attrs.get("label"), live, head)), memo)
                if node.kind == "for":
                    body_live.discard(node.attrs["binding"])
                updated = live | iterator_uses | body_live
                if updated == head:
                    break
                head = updated
            live = head
        elif node.kind in {"with", "unsafe"}:
            live = live_block(node.attrs["body"], live, deferred, loops, _uses) | uses(node, _uses)
        elif node.kind == "defer":
            # The normal path still needs these names in live. Only an exit
            # before this point can bypass their use during cleanup.
            deferred.difference_update(registrations.pop())
        elif node.kind == "return":
            live = uses(node, _uses) | deferred
        elif node.kind in {"break", "continue"}:
            # What follows in the block may return; the jump reaches the code after or at the head of its loop.
            _, after, head = next(loop for loop in reversed(loops) if node.value in {None, loop[0]})
            live = set(after if node.kind == "break" else head) | deferred
        else:
            if node.kind == "bind":
                live.discard(node.attrs["binding"])
            elif node.kind == "destructure":
                live.difference_update(b.attrs["binding"] for b in node.attrs["bindings"])
            live.update(uses(node, _uses))
        live.update(deferred)
        node.attrs["live_before"] = sorted(live)
    return live


def analyze_liveness(ir, *, stable=False):
    if type(stable) is not bool:
        raise TypeError("stable must be a boolean")
    Bindings(ir, stable=stable).run()
    for function in ir.functions.values():
        live_block(function.children)


def effective_live(ir, identities):
    """A live binding keeps every binding it may depend on alive, transitively.

    `binding_info[id]["origins"]` holds the roots a view or alias may refer to. A
    root is itself a binding and may carry origins of its own (an alias of an
    alias, a view of an aliased buffer), so the closure follows every edge. The
    walk visits each binding once, so cycles terminate, and it only reads
    `binding_info` and the argument. Origin sentinels (TEMPORARY, CONTEXT, EXPIRED
    are negative) stay in the result, as before, but are never traversed. A
    non-negative id without a `binding_info` entry is a bug in the caller or in
    origins and raises KeyError rather than being ignored.
    """
    result = set(identities)
    pending = list(result)
    info = ir.binding_info
    while pending:
        identity = pending.pop()
        if identity < 0:
            continue
        for root in set(info[identity].get("origins", ())) | set(info[identity].get("arena_roots", ())):
            if root not in result:
                result.add(root)
                pending.append(root)
    return result


def insert_last_use_drops(ir, *, record=None):
    count = 0

    def block(body, parameter_owners=()):
        nonlocal count
        candidates = set(parameter_owners)
        output = []
        for node in body:
            for key in ("body", "else"):
                if key in node.attrs:
                    node.attrs[key] = block(node.attrs[key])
            output.append(node)
            if (node.kind == "bind" and not node.attrs.get("borrow_alias")
                    and owns(node.attrs["resolved"], ir.records)):
                candidates.add(node.attrs["binding"])
            elif node.kind == "destructure":
                candidates.update(b.attrs["binding"] for b in node.attrs["bindings"]
                                  if owns(b.attrs["resolved"], ir.records))
            # One closure over all three: reachability distributes over their union.
            retained = effective_live(ir, {*node.attrs.get("live_after", ()), *node.attrs.get("deferred_live", ()),
                                           *node.attrs.get("task_keeps", ())})  # task_keeps: arena_provenance.py
            if node.kind in {"return", "break", "continue"}:
                # Existing structured cleanup handles these exits, including owners
                # whose last use occurs in the return expression.
                continue
            for identity in sorted(candidates - retained, reverse=True):
                if record is not None:
                    record(node, identity)
                info = ir.binding_info[identity]
                output.append(Node("drop", node.token, info["name"], attrs={
                    "binding": identity, "type": info["type"], "automatic": True,
                }))
                candidates.remove(identity)
                count += 1
        return output

    for function in ir.functions.values():
        parameters = [p.attrs["binding"] for p in function.attrs["params"]
                      if not p.attrs["mutable"] and not p.attrs.get("readonly") and owns(p.attrs["type"], ir.records)]
        function.children = block(function.children, parameters)
    ir.analysis_stats["last_use_drops"] = count
