"""Cleanup bodies as call-graph edges.

Destroying a value runs the Cleanup body of its type and of every value it holds.
No node of the lowered program spells that call, so each analysis that follows
calls asks this module for the missing edges. They are may-edges: ownership ends
on some path, so a function counts as destroying every owner it holds, also one
that it moves out on every path.
"""
from crank_lang.frontend.frontend import ALLOCATOR_FORMS, Diagnostic, Node, Ty, expression_children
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
    """The Cleanup functions each function of one lowered program may run by destroying a value."""
    def __init__(self, ir):
        self.ir = ir
        self.known = {}
        self.chosen = {}
        self.plans = None
        # A program without a Cleanup impl pays this one pass over its records.
        if any(isinstance(record.attrs.get("drop"), str) for record in ir.records.values()):
            from crank_lang.backends.shared.backend_cleanup import DestructionPlans
            self.plans = DestructionPlans(ir.records)

    def of_type(self, ty):
        if self.plans is None or not isinstance(ty, Ty) or not owns(ty, self.ir.records): return ()
        return self.plans.drop_functions(ty)

    def of_function(self, function):
        """Cleanup function name -> the first node that may run it, in source order."""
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
                # An arm of several variants also ends the owners that a pattern drops.
                for _, _, _, dropped in node.children[0].attrs.get("layouts", ()):
                    for _, ty, _ in dropped: yield node, ty, node
            elif kind == "drop": yield node, node.attrs.get("type"), node
            elif kind == "assign": yield node, node.children[0].attrs.get("resolved"), node.children[0]
            elif kind in _VALUE_NODES and not (kind == "prefix" and node.value in {"ref", "mut"}):
                yield node, node.attrs.get("resolved"), node
            if kind == "call" and self.ir.call_parts(node)[0] not in self.ir.functions:
                # slab_clear(mut slab) ends the elements of a slab that its caller still owns.
                for argument in node.children[1:]:
                    if argument.kind == "prefix" and argument.value == "mut":
                        yield node, argument.children[0].attrs.get("resolved"), argument.children[0]


# What a lowered body may hold in a pool task. A node or a part that is not listed here, such as
# one of a new language feature, keeps its spawn on the caller until somebody adds it.
_POOL_NODES = frozenset({
    "bind", "destructure", "assign", "return", "expr", "if", "while", "for", "break", "continue", "defer",
    "name", "literal", "static_table", "function_ref", "prefix", "binary", "cast", "call", "array", "record", "variant",
    "member", "index", "slice", "deref", "enum_is", "enum_take", "enum_borrow",
})
_POOL_PARTS = frozenset({"body", "else", "fields", "bindings", "pattern"})
_ALLOCATOR_OPERATIONS = frozenset(ALLOCATOR_FORMS.values())  # an arena of two tasks keeps them apart (arena_provenance.py)


def keep_effects_on_caller(ir):
    """Take a spawn off the thread pool unless its task only does what a pool task may do.

    task_forms chooses the spawns that may gain from the pool before types are known, by the
    names in the source. This decides on the lowered program, where every call names the
    function it runs, also the calls of a trait method, an iteration, a closure and a Cleanup.
    It runs before the batches are closed (task_forms.end_batch); a spawn without the mark is
    an ordinary call at its place in the source.

    Returns a warning W300 for each scope that cannot overlap because every task starts a program."""
    drops, verdicts, warnings = DropCalls(ir), {}, []
    for function in ir.functions.values(): _unmark(function.children, drops, verdicts, warnings)
    return warnings


def _unmark(body, drops, verdicts, warnings):
    inline, spawns = set(), []
    for node in body:
        waited = node.attrs.get("task_wait")
        if waited and inline:
            left = [handle for handle in waited if handle not in inline]
            if left: node.attrs["task_wait"] = left
            else: del node.attrs["task_wait"]
        if node.attrs.get("task_parallel"):
            inline.discard(node.value)
            reason = _spawn_on_caller(node.children[0], drops, verdicts)
            if reason is not None:
                del node.attrs["task_parallel"]
                node.attrs["on_caller"] = reason  # task_report.py
                inline.add(node.value)
        if node.kind == "bind" and node.children[0].attrs.get("task_spawn"): spawns.append(node)
        for key in ("body", "else"): _unmark(node.attrs.get(key, ()), drops, verdicts, warnings)
    # The spawns of one scope stand in one block. A scope that asks for the caller gets no warning.
    if len(spawns) < 2: return
    from crank_lang.frontend.task_forms import SEQUENTIAL  # a program without tasks never loads it
    if all("on_caller" in node.attrs and node.attrs["on_caller"] != SEQUENTIAL and _starts_program(node.children[0], drops.ir) for node in spawns):
        warnings.append(Diagnostic("W300", "no task of this scope can run beside another: each starts a program (process.run) "
                                   "and runs on the caller", spawns[0].children[0].token,
                                   "process.children, process.start and process.wait_any run several programs at once; "
                                   "with task.sequential() the scope says that it wants one after the other"))


PROGRAM_START = "host_process_"  # a text without it starts none by itself
_PROGRAM_STARTS = frozenset({"host_process_run", "host_process_inherit", "host_process_pipeline", "host_process_start"})


def _starts_program(call, ir):
    """Whether this spawned call, or a function given to it, can reach the start of another program."""
    pending, seen = [call], set()
    while pending:
        for name in _named_functions(pending.pop(), ir):
            if name in _PROGRAM_STARTS: return True
            if name not in ir.functions or name in seen: continue
            seen.add(name)
            if name in ir.imported:
                if ir.imported[name].starts_program: return True
            else: pending.append(ir.functions[name])
    return False


def _named_functions(start, ir):
    """What this node and those in it call by name or pass on as a function."""
    for node in (start, *_nodes(start)):
        if node.kind == "function_ref": yield node.value
        elif node.kind == "call" and not node.attrs.get("indirect"): yield ir.call_parts(node)[0]


def program_starters(ir):
    """The functions of ir that can reach the start of another program, as _starts_program finds it for one call."""
    callers, pending = {}, []
    for name, function in ir.functions.items():
        if name in ir.imported:
            if ir.imported[name].starts_program: pending.append(name)
            continue
        # _named_functions for each body of a module costs the check of that module 2% more, this 1%.
        nodes = list(function.children)
        while nodes:
            node = nodes.pop()
            kind, attrs = node.kind, node.attrs
            if kind == "name" or kind == "literal": continue
            if kind == "function_ref": callers.setdefault(node.value, set()).add(name)
            elif kind == "call" and "indirect" not in attrs: callers.setdefault(node.children[0].value, set()).add(name)
            nodes += node.children
            if attrs:
                for key in ("body", "else", "arms"):
                    if key in attrs: nodes += attrs[key]
                if attrs.get("fields"): nodes += attrs["fields"].values()
    pending += _PROGRAM_STARTS
    found = set()
    while pending:
        for caller in callers.get(pending.pop(), ()):
            if caller not in found: found.add(caller); pending.append(caller)
    return found


def _spawn_on_caller(call, drops, verdicts):
    # The caller evaluates the arguments; a function among them may be called by the task.
    if call.kind != "call" or call.attrs.get("indirect"): return "it calls a function value"
    roots = {drops.ir.call_parts(call)[0]}
    roots.update(node.value for node in _nodes(call) if node.kind == "function_ref")
    return why_on_caller(tuple(sorted(roots)), drops, verdicts)


def why_on_caller(roots, drops, verdicts):
    """What these functions, or one that they reach, may do that a pool task may not, or None."""
    if roots not in verdicts:
        pending, seen, reason = [(name, None) for name in roots], set(roots), None
        while pending and reason is None:
            name, destroyed = pending.pop()
            function = drops.ir.functions.get(name)
            if name in drops.ir.imported and drops.ir.imported[name].starts_program: reason = "it starts a program in another module"; break
            if function is None or function.attrs.get("using"): reason = "it calls a function that is not known here"; break
            reached = [(drop, node.token.line) for drop, node in drops.of_function(function).items()]
            for node in _nodes(function):
                reason = _node_on_caller(node, drops.ir, reached)
                if reason is not None: break
            if reason is not None and destroyed is not None:
                reason = f"it may destroy a value on line {destroyed}, and {reason} in its Cleanup body"
            for name, line in reached:
                if name not in seen: seen.add(name); pending.append((name, line if line is not None else destroyed))
        verdicts[roots] = reason
    return verdicts[roots]


def _node_on_caller(node, ir, reached):
    """Why a pool task may not run this node, or None; adds the function it names to reached."""
    from crank_lang.frontend.task_forms import TASK_SAFE_INTRINSICS
    at = f"on line {node.token.line}"
    if node.kind not in _POOL_NODES: return f"it has {node.kind} {at}"
    for key, part in node.attrs.items():
        if key not in _POOL_PARTS and (isinstance(part, Node) or isinstance(part, (list, tuple)) and part and isinstance(part[0], Node)):
            return f"it has {node.kind} {at}"
    if node.kind == "function_ref": reached.append((node.value, None))
    elif node.kind == "call":
        if node.attrs.get("indirect"): return f"it calls a function value {at}"
        target = ir.call_parts(node)[0]
        if target in ir.functions: reached.append((target, None))
        elif target not in TASK_SAFE_INTRINSICS and target not in _ALLOCATOR_OPERATIONS: return f"it calls {target} {at}"
    return None
