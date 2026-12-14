"""Drop bodies as call-graph edges.

Destroying a value runs the Drop body of its type and of every value it holds.
No node of the lowered program spells that call, so each analysis that follows
calls asks this module for the missing edges. They are may-edges: ownership ends
on some path, so a function counts as destroying every owner it holds, also one
that it moves out on every path.
"""
from crank_lang.frontend.frontend import Node, Ty, expression_children
from crank_lang.semantics.ownership import owns

# These create or take over an owner, which a failing path may destroy.
_VALUE_NODES = frozenset({"call", "array", "record", "variant", "enum_take", "prefix", "cast", "binary"})


def _nodes(function):
    pending = list(reversed(function.children))
    while pending:
        node = pending.pop()
        if not isinstance(node, Node): continue
        yield node
        nested = [*expression_children(node)]
        for key in ("body", "else", "arms"): nested.extend(node.attrs.get(key, ()))
        pending.extend(reversed(nested))


class DropCalls:
    """The Drop functions each function of one lowered program may run by destroying a value."""
    def __init__(self, ir):
        self.ir = ir
        self.known = {}
        self.chosen = {}
        self.plans = None
        # A program without a Drop impl pays this one pass over its records.
        if any(isinstance(record.attrs.get("drop"), str) for record in ir.records.values()):
            from crank_lang.backends.shared.backend_cleanup import DestructionPlans
            self.plans = DestructionPlans(ir.records)

    def of_type(self, ty):
        if self.plans is None or not isinstance(ty, Ty) or not owns(ty, self.ir.records): return ()
        return self.plans.drop_functions(ty)

    def of_function(self, function):
        """Drop function name -> the first node that may run it, in source order."""
        if self.plans is None: return {}
        if function.value not in self.known:
            found = self.known[function.value] = {}
            supplied, chosen = set(), set()
            for node, ty, typed in self._destroyed(function):
                for name in self.of_type(ty):
                    found.setdefault(name, node)
                    if typed.attrs.get("supplied_type"): supplied.add(name)
                    elif node.kind != "drop": chosen.add(name)  # a drop node repeats the type of its binding
            self.chosen[function.value] = supplied - chosen
        return self.known[function.value]

    def supplied_to(self, function):
        """The names of of_function whose type came only from a type argument of the caller."""
        self.of_function(function)
        return self.chosen.get(function.value, frozenset())

    def _destroyed(self, function):
        """(node, type it may destroy, node the type was read from)."""
        for parameter in function.attrs.get("params", ()):
            if not parameter.attrs.get("readonly") and not parameter.attrs.get("mutable"):
                yield parameter, parameter.attrs.get("type"), parameter
        for node in _nodes(function):
            kind = node.kind
            if kind == "bind" and not node.attrs.get("borrow_alias"): yield node, node.attrs.get("resolved"), node
            elif kind == "destructure":
                for binding in node.attrs.get("bindings", ()): yield node, binding.attrs.get("resolved"), binding
            elif kind == "drop": yield node, node.attrs.get("type"), node
            elif kind == "assign": yield node, node.children[0].attrs.get("resolved"), node.children[0]
            elif kind in _VALUE_NODES and not (kind == "prefix" and node.value in {"ref", "mut"}):
                yield node, node.attrs.get("resolved"), node
            if kind == "call" and self.ir.call_parts(node)[0] not in self.ir.functions:
                # slab_clear(mut slab) ends the elements of a slab that its caller still owns.
                for argument in node.children[1:]:
                    if argument.kind == "prefix" and argument.value == "mut":
                        yield node, argument.children[0].attrs.get("resolved"), argument.children[0]


def keep_drop_effects_on_caller(ir):
    """Take a spawn off the thread pool when its task may run a Drop body with an observable effect.

    task_forms chooses the pooled spawns before types are known, so it cannot see
    destruction. This runs before the batches are closed (task_forms.end_batch);
    a spawn without the mark is an ordinary call at its place in the source."""
    drops = DropCalls(ir)
    if drops.plans is None: return
    verdicts = {}
    for function in ir.functions.values(): _unmark(function.children, drops, verdicts)


def _unmark(body, drops, verdicts):
    inline = set()
    for node in body:
        waited = node.attrs.get("task_wait")
        if waited and inline:
            left = [handle for handle in waited if handle not in inline]
            if left: node.attrs["task_wait"] = left
            else: del node.attrs["task_wait"]
        if node.attrs.get("task_parallel"):
            inline.discard(node.value)
            if not _pool_safe(node.children[0], drops, verdicts):
                del node.attrs["task_parallel"]
                inline.add(node.value)
        for key in ("body", "else"): _unmark(node.attrs.get(key, ()), drops, verdicts)


def _target(node, ir):
    if node.kind == "call": return ir.call_parts(node)[0]
    return node.value if node.kind == "function_ref" else None


def _pool_safe(call, drops, verdicts):
    roots = {_target(node, drops.ir) for node in _nodes(Node("expr", call.token, children=[call]))}
    return pool_safe(tuple(sorted(name for name in roots if name in drops.ir.functions)), drops, verdicts)


def pool_safe(roots, drops, verdicts):
    """Whether no Drop body reached from these functions leaves what a pool task may do."""
    from crank_lang.frontend.task_forms import TASK_SAFE_INTRINSICS
    functions = drops.ir.functions
    if roots in verdicts: return verdicts[roots]
    # A visit is (function, whether a Drop body led there): task_forms checked the others.
    pending = [(name, False) for name in roots]
    seen, safe = set(pending), True
    while pending and safe:
        name, dropping = pending.pop()
        following = [(drop, True) for drop in drops.of_function(functions[name])]
        for node in _nodes(functions[name]):
            target = _target(node, drops.ir)
            if target in functions: following.append((target, dropping))
            elif dropping and (node.kind in {"unsafe", "with"} or node.kind == "call"
                               and (node.attrs.get("indirect") or target not in TASK_SAFE_INTRINSICS)):
                safe = False
                break
        for visit in following:
            if visit not in seen: seen.add(visit); pending.append(visit)
    verdicts[roots] = safe
    return safe
