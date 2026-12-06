"""Lexical binding identities and conservative structured control-flow liveness.

IDs distinguish shadowed names. Loop liveness is solved to a fixed point, and
pending deferred expressions remain live through their scope's cleanup boundary.
"""
from frontend import Node, expression_children
from ownership import owns


def uses(node):
    result = set()
    if node.kind == "name" and "binding" in node.attrs:
        result.add(node.attrs["binding"])
    for child in expression_children(node):
        result.update(uses(child))
    return result


class Bindings:
    def __init__(self, ir):
        self.ir = ir
        self.info = {}
        self.env = {}

    def declare(self, node, ty, kind="local", parameter=None):
        identity = len(self.info)
        node.attrs["binding"] = identity
        self.info[identity] = {
            "name": node.value,
            "type": ty,
            "kind": kind,
            "parameter": parameter,
            "mutable": node.attrs.get("mutable", False),
            "token": node.token,
        }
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
            for index, parameter in enumerate(function.attrs["params"]):
                self.declare(parameter, parameter.attrs["type"], "parameter", index)
            self.block(function.children)
        self.ir.binding_info = self.info
        return self.info


def live_block(body, live_out=(), pending_deferred=()):
    deferred = set(pending_deferred)
    for node in body:
        if node.kind == "defer":
            deferred.update(uses(node))
    live = set(live_out) | deferred
    for node in reversed(body):
        node.attrs["live_after"] = sorted(live)
        node.attrs["deferred_live"] = sorted(deferred)
        if node.kind == "if":
            yes = live_block(node.attrs["body"], live, deferred)
            no = live_block(node.attrs["else"], live, deferred)
            live = yes | no | uses(node)
        elif node.kind in {"for", "while"}:
            iterator_uses = uses(node)
            head = live | iterator_uses
            while True:
                body_live = live_block(node.attrs["body"], head, deferred)
                if node.kind == "for":
                    body_live.discard(node.attrs["binding"])
                updated = live | iterator_uses | body_live
                if updated == head:
                    break
                head = updated
            live = head
        elif node.kind in {"with", "unsafe"}:
            live = live_block(node.attrs["body"], live, deferred) | uses(node)
        elif node.kind == "return":
            live = uses(node) | deferred
        else:
            if node.kind == "bind":
                live.discard(node.attrs["binding"])
            elif node.kind == "destructure":
                live.difference_update(b.attrs["binding"] for b in node.attrs["bindings"])
            live.update(uses(node))
        live.update(deferred)
        node.attrs["live_before"] = sorted(live)
    return live


def analyze_liveness(ir):
    Bindings(ir).run()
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


def insert_last_use_drops(ir):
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
            retained = effective_live(ir, node.attrs.get("live_after", ()))
            retained |= effective_live(ir, node.attrs.get("deferred_live", ()))
            if node.kind in {"return", "break", "continue"}:
                # Existing structured cleanup handles these exits, including owners
                # whose last use occurs in the return expression.
                continue
            for identity in sorted(candidates - retained, reverse=True):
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
