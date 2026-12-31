"""Lexical binding identities and conservative structured control-flow liveness.

IDs distinguish shadowed names. Loop liveness is solved to a fixed point, and
pending deferred expressions remain live through their scope's cleanup boundary.
"""
from bisect import bisect_left, insort

from crank_lang.frontend.error_handlers import diverges
from crank_lang.frontend.frontend import Node, expression_children
from crank_lang.semantics.ownership import owns


def uses(node, memo=None):
    """Bindings read by `node`. With `memo`, the caller keeps one answer per node.

    `memo` maps id(node) to (node, bindings): holding the node keeps its id from
    being reused while the memo lives. A memoized set is shared, so the caller
    must not change it. `analyze_liveness` fills one while it resolves names, and
    `live_block` makes one for a single loop statement when it was given none.
    """
    if memo is not None:
        known = memo.get(id(node))
        if known is not None:
            return known[1]
    result = set()
    pending = [node]
    extend = pending.extend
    for item in pending:  # grows while it is read
        kind = item.kind
        attrs = item.attrs
        if kind == "name":
            if "binding" in attrs:
                result.add(attrs["binding"])
        if kind == "call":
            extend(expression_children(item))
        else:
            if item.children:
                extend(item.children)
            if "fields" in attrs:
                extend(attrs["fields"].values())
    if memo is not None:
        memo[id(node)] = (node, result)
    return result


def _primitive(value):
    if value is None or type(value) is str or type(value) is int:
        return True
    return type(value) is tuple and all(_primitive(item) for item in value)


_PLAIN = frozenset({"literal", "name"})  # the operands of most indexes; a field may stand on a call


class Bindings:
    def __init__(self, ir, *, stable=False, first=0):
        self.ir = ir
        self.stable = stable
        self.first = first  # the lowest number of a binding: modules that are joined later number apart
        self.info = {}
        self.env = {}
        self.function = None  # its name
        self._function_identity = None
        self._stable_prefix = None
        self._local_ordinal = 0
        self._prefix_identities = {}
        # With a dict here (analyze_liveness only), resolving the names of a
        # statement also records what `uses` would answer for it. `rebound` tells
        # that a node already held another binding: it may be reachable twice, so
        # an answer recorded earlier may be out of date and none can be used. The
        # same holds when one of the `unresolved` names has a binding at the end.
        self.collected = None
        self.callees = None  # optional direct calls in the current function
        self.rebound = False
        self.unresolved = []
        self.indexes = []  # with collected: the indexes and ranges that capture_bases has to look at

    @staticmethod
    def _prefix_for_identity(identity):
        if type(identity) is not tuple or not _primitive(identity):
            raise ValueError("Stable function identity must be a tuple")
        import hashlib
        import json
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
            identity = self.first + len(self.info)
            while identity in self.info:
                identity += 1
        if self.collected is not None and node.attrs.get("binding", identity) != identity:
            self.rebound = True
        node.attrs["binding"] = identity
        binding = {
            "name": node.value,
            "type": ty,
            "kind": kind,
            "parameter": parameter,
            "mutable": node.attrs.get("mutable", False),
            "token": node.token,
        }
        if binding["mutable"] and ty.name == "slice" and kind == "local":
            binding["moves"] = True
            self.ir.moving_views.add(self.function)
        if self._function_identity is not None:
            binding["function_instance_id"] = self._function_identity
            binding["local_ordinal"] = ordinal
        self.info[identity] = binding
        self.env[node.value] = identity
        return identity

    def expression(self, node):
        # One worklist for the whole expression, as in `_collect`: no call per operand,
        # and no limit on depth. The names of a block do not change while one of its
        # expressions is resolved, so the order of the visits does not show.
        binding_of = self.env.get
        pending = [node]
        extend = pending.extend
        for item in pending:  # grows while it is read
            kind = item.kind
            if kind == "name":
                value = item.value
                if value != "context":
                    identity = binding_of(value)
                    if identity is not None:
                        item.attrs["binding"] = identity
            if kind == "call" or "fields" in item.attrs:
                extend(expression_children(item))
            elif item.children:
                extend(item.children)

    def _collect(self, node):
        """Resolve the operands of statement `node` and record its `uses`.

        `uses` reads every name that has a binding, also one this pass does not
        resolve, and visits the same operands from a statement's children on. A
        statement that is itself a name or call, or holds fields, is left to it.
        """
        binding_of = self.env.get
        found = set()
        pending = [*node.children]
        extend = pending.extend
        for item in pending:  # grows while it is read
            kind = item.kind
            attrs = item.attrs
            if kind == "name":
                identity = binding_of(item.value)
                if identity is not None and item.value != "context":
                    if attrs.setdefault("binding", identity) != identity:
                        self.rebound = True
                        attrs["binding"] = identity
                    found.add(identity)
                elif "binding" in attrs:
                    found.add(attrs["binding"])
                else:
                    self.unresolved.append(item)
            if kind == "call" or "fields" in attrs:
                extend(expression_children(item))
            elif item.children:
                children = item.children
                extend(children)
                if kind == "index" or kind == "slice":
                    # Listed once, at its first operand that is not plain: no copy of the operands.
                    for position in range(1, len(children)):
                        if children[position].kind not in _PLAIN:
                            self.indexes.append(item)
                            break
        if node.kind != "name" and node.kind != "call" and "fields" not in node.attrs:
            self.collected[id(node)] = (node, found)
        else:
            self.callees = None  # operands only, never the statement itself
            return
        if self.callees is not None:
            self._collect_calls(node, pending)

    def _collect_calls(self, node, operands):
        # The completed binding worklist contains exactly the runtime
        # operands, including fields. Read it only for module summaries,
        # keeping the ordinary binding loop free of per-operand checks.
        if node.kind in {"bind", "destructure", "for"}:
            if "else" in node.attrs or node.kind != "for" and "body" in node.attrs:
                self.callees = None
                return
        for item in operands:
            attrs = item.attrs
            if "body" in attrs or "else" in attrs:
                # The binding walk cannot see scopes inside expressions.
                # Decline the entire function, even its preceding calls.
                self.callees = None
                return
            if item.kind == "call" and "indirect" not in attrs:
                callee = item.children[0].value
                if callee in self.ir.functions: self.callees.add(callee)

    def block(self, body):
        # Names of this block go to a copy, made at its first declaration.
        outer = self.env
        for node in body:
            if self.collected is not None:
                self._collect(node)
            else:
                for child in node.children:
                    self.expression(child)
            kind = node.kind
            if kind == "bind":
                if self.env is outer:
                    self.env = dict(outer)
                self.declare(node, node.attrs["resolved"])
            elif kind == "destructure":
                if self.env is outer:
                    self.env = dict(outer)
                for binding in node.attrs["bindings"]:
                    self.declare(binding, binding.attrs["resolved"])
            elif kind == "for":
                before_loop = self.env
                self.env = dict(before_loop)
                self.declare(node, node.children[0].attrs["resolved"].elem, "iteration")
                self.block(node.attrs["body"])
                self.env = before_loop
            else:
                for key in ("body", "else"):
                    if key in node.attrs:
                        self.block(node.attrs[key])
        self.env = outer

    def run(self):
        starts = self.starts = {}  # function -> the number of its first binding; they follow each other
        summary = getattr(self.ir, "_summary_callees", None) if self.collected is not None else None
        for name, function in self.ir.functions.items():
            if self.first: starts[function.value] = self.first + len(self.info)
            self.env, self.function = {}, name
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
            if summary is not None and function.attrs.keys().isdisjoint(("fields", "body", "else")):
                self.callees = set()
            self.block(function.children)
            if self.callees is not None:
                summary[name] = self.callees
                self.callees = None
        self.ir.binding_info = self.info
        return self.info


# Statements after which control does not simply go on to the next one, or that
# hold a block or a registration. Every other statement only ends and reads.
_CONTROL = frozenset({"if", "for", "while", "with", "unsafe", "defer", "return", "break", "continue"})


def live_block(body, live_out=(), pending_deferred=(), loops=(), _uses=None):
    """`loops` holds (label, live after the loop, live at its head), innermost last.

    `_uses` is private: the memo for `uses` that `analyze_liveness` filled, or that
    an outermost loop statement makes for the repeated analyses of its body. The
    latter ends with that loop statement. Nothing here changes what `uses` reads:
    only the live_* facts are written, each as a list of its own.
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
    # The same sets in order. What is live before a statement is live after the
    # one above it, so an ordered list is made again only when its set changes.
    ordered = sorted(live)
    ordered_deferred = sorted(deferred)
    for node in reversed(body):
        kind = node.kind
        attrs = node.attrs
        attrs["live_after"] = ordered.copy()
        attrs["deferred_live"] = ordered_deferred.copy()
        if kind not in _CONTROL:
            # A plain statement changes a few bindings: edit the order in place.
            # Every fact above holds its own copy of it.
            read = uses(node, _uses)
            if kind == "bind" or kind == "destructure":
                for ended in (node,) if kind == "bind" else attrs["bindings"]:
                    identity = ended.attrs["binding"]
                    if identity in live and identity not in read and identity not in deferred:
                        live.remove(identity)
                        del ordered[bisect_left(ordered, identity)]
            if not live.issuperset(read):
                for identity in read - live:
                    insort(ordered, identity)
                live |= read
            attrs["live_before"] = ordered.copy()
            continue
        if kind == "if":
            yes = live_block(attrs["body"], live, deferred, loops, _uses)
            other = attrs["else"]
            no = live_block(other, live, deferred, loops, _uses) if other else live
            updated = yes | no | uses(node, _uses)
        elif kind == "for" or kind == "while":
            memo = {} if _uses is None else _uses
            iterator_uses = uses(node, memo)
            head = live | iterator_uses
            while True:
                body_live = live_block(attrs["body"], head, deferred, (*loops, (attrs.get("label"), live, head)), memo)
                if kind == "for":
                    body_live.discard(attrs["binding"])
                updated = live | iterator_uses | body_live
                if updated == head:
                    break
                head = updated
        elif kind == "with" or kind == "unsafe":
            updated = live_block(attrs["body"], live, deferred, loops, _uses) | uses(node, _uses)
        elif kind == "defer":
            # The normal path still needs these names in live. Only an exit
            # before this point can bypass their use during cleanup.
            deferred.difference_update(registrations.pop())
            ordered_deferred = sorted(deferred)
            attrs["live_before"] = ordered.copy()
            continue
        elif kind == "return":
            updated = uses(node, _uses) | deferred
        elif kind == "break" or kind == "continue":
            # What follows in the block may return; the jump reaches the code after or at the head of its loop.
            _, after, head = next(loop for loop in reversed(loops) if node.value in {None, loop[0]})
            updated = set(after if kind == "break" else head)
        updated |= deferred
        if updated != live:
            ordered = sorted(updated)
        live = updated
        attrs["live_before"] = ordered.copy()
    return live


def analyze_liveness(ir, *, stable=False, first=0):
    """Returns the indexes and ranges with an operand that may have an effect (ir/captured_bases.py)."""
    if type(stable) is not bool:
        raise TypeError("stable must be a boolean")
    bindings = Bindings(ir, stable=stable, first=first)
    bindings.collected = {}
    bindings.run()
    if first: ir.binding_starts = bindings.starts
    current = not bindings.rebound and not any("binding" in name.attrs for name in bindings.unresolved)
    memo = bindings.collected if current else None
    for function in ir.functions.values():
        live_block(function.children, _uses=memo)
    return bindings.indexes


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
        binding = info[identity]
        for key in ("origins", "arena_roots"):
            for root in binding.get(key, ()):
                if root not in result:
                    result.add(root)
                    pending.append(root)
    return result


def _arms_that_ignore(scope, records, is_owner):
    """(body, tags, known) of each arm of a consuming match that ignores the owners in its variants.

    tags are the variants of the arm that own; known says that it is one variant and has no other. The matched
    value is a hidden binding, which a pattern can only read first in its arm. A match of one arm tests nothing, so its value ends with its last use as any other.
    An enum with a Cleanup impl of its own ends whole, so no arm takes from it and each one ends it."""
    scrutinee = scope[0]
    if not (scrutinee.kind == "bind" and scrutinee.attrs.get("match_scrutinee")) or scrutinee.attrs.get("borrow_alias"): return
    record = records.get(scrutinee.attrs["resolved"].name)
    if record is None or record.kind != "enum": return
    whole = bool(record.attrs.get("drop"))
    owning = {tag for tag, variant in enumerate(record.children, 1) if whole or is_owner(variant.attrs["type"])}
    if not owning: return
    variants = set(range(1, len(record.children) + 1))

    def reads(node, kinds):
        return node.kind in kinds and node.children[0].value == scrutinee.value

    chain, tested = scope[1:], False
    while chain is not None:
        test = chain[0].children[0] if len(chain) == 1 and chain[0].kind == "if" else None
        tags, pending = set(), [test] if test is not None else []
        while pending:
            node = pending.pop()
            if reads(node, {"enum_is"}): tags.add(node.attrs["tag"])
            elif node.kind == "binary" and node.value == "or": pending.extend(node.children)
        if not tags and not tested: return
        arm, chain = (chain[0].attrs["body"], chain[0].attrs["else"]) if tags else (chain, None)
        held = tags or variants
        left, variants, tested = owning & held, variants - tags, True
        # enum_lowering keeps an empty final arm as a single if(true) {}.
        # An empty branch can still evaluate a call or precede more statements.
        empty = not arm or (len(arm) == 1 and arm[0].kind == "if" and arm[0].children[0].kind == "literal"
                            and not arm[0].attrs["body"] and not arm[0].attrs["else"])
        if whole or left and not empty and not (arm[0].children and reads(arm[0].children[0], {"enum_take", "enum_borrow"})):
            yield arm, tuple(sorted(left)), len(held) == 1 and not whole, whole or diverges(arm)


def insert_last_use_drops(ir, *, record=None):
    count = 0
    info = ir.binding_info
    # Bindings met so far, and the roots of those that have any. This pass changes
    # no root, so each is read once and only bindings with roots are walked again.
    # A missing entry still raises KeyError, whether or not an owner is pending.
    met, rooted = set(), {}
    # A named declaration has the same ownership throughout one pass.
    # Element types and Id handles need more than the name alone.
    ownership = {}

    def is_owner(ty):
        if ty.elem is not None or ty.size is not None:
            return owns(ty, ir.records)
        known = ownership.get(ty.name)
        if known is None:
            known = ownership[ty.name] = owns(ty, ir.records)
        return known

    def retained_by(identities):
        """effective_live(ir, identities) over the roots already read."""
        if identities <= met and rooted.keys().isdisjoint(identities):
            return identities
        result = set(identities)
        pending = result
        while pending:
            for identity in pending - met:
                if identity >= 0:
                    binding = info[identity]
                    roots = {*binding.get("origins", ()), *binding.get("arena_roots", ())}
                    if roots:
                        rooted[identity] = roots
                met.add(identity)
            reached = set()
            for identity in rooted.keys() & pending:
                reached |= rooted[identity]
            pending = reached - result
            result |= pending
        return result

    def block(body, parameter_owners=()):
        nonlocal count
        candidates = set(parameter_owners)
        output = []
        for node in body:
            if node.attrs.get("match_scope") and node.attrs["body"]:
                scrutinee = node.attrs["body"][0]
                for arm, tags, known, forgotten in list(_arms_that_ignore(node.attrs["body"], ir.records, is_owner)):
                    identity = scrutinee.attrs["binding"]
                    if arm and identity in retained_by({*uses(arm[0]), *arm[0].attrs.get("live_after", ()), *arm[0].attrs.get("deferred_live", ())}):
                        raise ValueError("compiler error: an arm needs the matched value that it ignores")
                    arm.insert(0, Node("drop", arm[0].token if arm else node.token, scrutinee.value, attrs={
                        "binding": identity, "type": info[identity]["type"], "automatic": True,
                        "arm_tags": tags, "tag_known": known, "forgotten": forgotten}))
                    count += 1
            for key in ("body", "else"):
                if key in node.attrs:
                    node.attrs[key] = block(node.attrs[key])
            output.append(node)
            if (node.kind == "bind" and not node.attrs.get("borrow_alias")
                    and is_owner(node.attrs["resolved"])):
                candidates.add(node.attrs["binding"])
            elif node.kind == "destructure":
                candidates.update(b.attrs["binding"] for b in node.attrs["bindings"]
                                  if is_owner(b.attrs["resolved"]))
            # One closure over all three: reachability distributes over their union.
            identities = {*node.attrs.get("live_after", ()), *node.attrs.get("deferred_live", ()),
                          *node.attrs.get("task_keeps", ())}  # task_keeps: arena_provenance.py
            if candidates or not identities <= met:
                retained = retained_by(identities)
            else:
                continue  # No owner is pending, and every binding here has its entry.
            if node.kind in {"return", "break", "continue"}:
                # Existing structured cleanup handles these exits, including owners
                # whose last use occurs in the return expression.
                continue
            if ("step_proof" in node.attrs or "range_exit" in node.attrs) and candidates - retained and diverges(output[:-1]):
                continue  # The end of a range loop whose body always leaves never runs, and stays last.
            for identity in sorted(candidates - retained, reverse=True):
                if record is not None:
                    record(node, identity)
                owner = info[identity]
                output.append(Node("drop", node.token, owner["name"], attrs={
                    "binding": identity, "type": owner["type"], "automatic": True,
                }))
                candidates.remove(identity)
                count += 1
        return output

    for function in ir.functions.values():
        parameters = [p.attrs["binding"] for p in function.attrs["params"]
                      if not p.attrs["mutable"] and not p.attrs.get("readonly") and is_owner(p.attrs["type"])]
        function.children = block(function.children, parameters)
    block = None  # its own closure cell would keep the types of the program until a full collection
    ir.analysis_stats["last_use_drops"] = count
