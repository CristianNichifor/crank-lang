"""Structured tasks, slice C1 of docs/design/concurrency-design.md (strategy A).

The sequential executor runs a task to completion at its spawn, so a scope
needs no node of its own below the checker: this pass rewrites the three
forms into statements every backend already compiles. A Task(T) handle is an
E!T local, an explicit join moves it, and the closing brace tries the
unjoined handles in spawn order. A program that uses none of the forms never
reaches this module.
"""
from copy import deepcopy

from crank_lang.frontend.builtin_registry import having
from crank_lang.frontend.closures import is_ref_fn_param
from crank_lang.frontend.error_handlers import _bundled_module
from crank_lang.frontend.traits import source_name
from crank_lang.frontend.frontend import core_module_path, BOOL, NUMBERS, TASK_CANCEL, TASK_EXECUTOR, TIME_CLOCK, TIME_DURATION, TIME_INSTANT, VOID, Fault, Node, Ty, is_host, made_token

NOT_A_HANDLE = "task.join consumes a handle of the enclosing task scope: task.join(move handle)"
SEQUENTIAL = "the scope has the executor task.sequential()"  # why a spawn runs on the caller
CANCELLED = "task cancelled"
DEADLINE = "deadline exceeded"
_VARIANTS = {CANCELLED: "Cancelled", DEADLINE: "DeadlineExceeded"}  # of task.Error (compiler_enums/task.crk)
FLAG = "__task_cancelled"
_VALUE = "__task_value"
_LOOPS = {"while", "for"}
# Static cost model of the inline cutoff, in estimated cycles. A pooled batch pays one lock, one
# broadcast and worker wake-ups before useful work, so the cost per pooled task falls as the batch
# grows; a callee whose whole static cost is below submit_cost(batch) runs at the spawn instead.
# SUBMIT_COST_BY_BATCH is measured by tools/task_submit_cost.c (one run, i9-9980HK, 4 threads):
# 1031, 406 and 257 ns more per pooled task than inline for batches of 2, 4 and 8, times the
# 2.4 GHz base clock (the first rounded up to 2500). The per-node weights below are estimates.
SUBMIT_COST_BY_BATCH = ((2, 2500), (4, 975), (8, 620))
TASK_SUBMIT_COST = SUBMIT_COST_BY_BATCH[0][1]  # the cost a lone pooled task or a pair pays
UNBOUNDED_COST = 1 << 62
_DEFAULT_NODE_COST = 1
_NODE_COST = {"call": 5, "index": 2, "slice": 2, "deref": 2, "record": 2, "array": 2, "match": 2}
_OPERATOR_COST = {"/": 25, "%": 25, "*": 3}  # integer division: 20-40 cycles of latency on current x86-64 and AArch64
_ALLOCATING_CALL_COST = 80  # one malloc fast path plus the counter update
_SQRT_COST = 20
# Built-in calls a pool task may make (drop_calls.py decides with it on the lowered program): arithmetic intrinsics and the system heap through owned
# values the task holds alone. Output, identity tokens, live-allocation reads, native providers
# and the arena slot table are process-wide state, so they are absent.
TASK_SAFE_INTRINSICS = having("task_safe")
_ALLOCATING_INTRINSICS = having("task_allocates")
# Match the full type. task.Cancel and task.Executor also have integer representations.
_SCALAR_ELEMENTS = frozenset(Ty(name) for name in NUMBERS) | {BOOL}
_PROBED = frozenset(NUMBERS - {"f32", "f64"} | {"bool"})  # a failure is the only way two catch fallbacks differ


def _owned(ty):
    """Whether a parameter of this type takes its argument by value that only moves: not a scalar, view or ref."""
    return ty.name not in _PROBED | {"f32", "f64", "str", "slice", "ref"}


def _result(token, ty):
    value = Node("name", token, _VALUE)
    return Node("prefix", token, "move", [value]) if _owned(ty) else value


def _can_fail(node):
    """Whether evaluating node can leave the statement: it holds a try, or a catch whose handler can."""
    if not isinstance(node, Node): return False
    if node.kind in {"closure", "fn"}: return False
    if node.kind == "prefix" and node.value == "try" or node.kind == "binary" and node.value == "catch": return True
    return any(_can_fail(child) for child in _operands(node))


def end_batch(node, pending, uses_of, conflict):
    """The pooled spawns still pending after a statement of a scope body, as (handle, uses) pairs.

    Pooled spawns of one batch run together, and after every spawn the caller runs itself. A bind
    whose uses conflict with a pending spawn waits for all of them first; the waits written further
    on lose the handles that ended here."""
    waited = node.attrs.get("task_wait")
    if waited:
        left = [handle for handle, _ in pending if handle in waited]
        if left: node.attrs["task_wait"] = left
        else: del node.attrs["task_wait"]
        pending = []
    if node.kind != "bind": return pending
    uses = uses_of(node.children[0])
    if any(conflict(uses, other) for _, other in pending):
        node.attrs["task_wait"] = [handle for handle, _ in pending]
        pending = []
    return [*pending, (node.value, uses)] if node.attrs.get("task_parallel") else pending


def _scalar_array(ty):
    """Fixed arrays of primitive values need no owner transfer or backing loan."""
    if ty.name != "array": return False
    while ty.name == "array": ty = ty.elem
    return ty in _SCALAR_ELEMENTS


def _moved_name(argument):
    return argument.kind == "prefix" and argument.value == "move" and argument.children[0].kind == "name"


def submit_cost(batch):
    """Estimated cycles one pooled task of a batch of this many pooled spawns pays over running
    inline: the measured cost of the largest probed batch not above it, so a batch between two
    probes is charged the smaller batch's (higher) cost."""
    cost = TASK_SUBMIT_COST
    for size, measured in SUBMIT_COST_BY_BATCH:
        if batch >= size: cost = measured
    return cost


def _spawn_call(statement):
    """The spawned call of a top-level let name = try spawn scope, f(...), else None."""
    if statement.kind != "bind" or not _try_of(statement.children[0], "spawn"): return None
    return statement.children[0].children[0].children[0]


def _node_cost(node):
    if node.kind == "binary": return _OPERATOR_COST.get(node.value, _DEFAULT_NODE_COST)
    if node.kind == "call" and node.children[0].kind in {"name", "member"}:
        name = node.children[0].value
        if name in _ALLOCATING_INTRINSICS: return _ALLOCATING_CALL_COST
        if name == "float.sqrt": return _SQRT_COST
    return _NODE_COST.get(node.kind, _DEFAULT_NODE_COST)


def _range_bound(bound, function, loop, call):
    """Integer literal here or at the direct spawn of this scalar leaf.

    A module interface records one static cost, independent of call arguments.
    Restrict substitution to the spawn's own file so changing a dependency's
    loop cannot leave a cached caller with a different placement decision.
    """
    if bound.kind == "name":
        if call is None or call.token.file != function.token.file or bound.value == loop.value:
            return None
        # The task pass runs before binding resolution. Reject a shadowed
        # parameter and require the loop to be a top-level statement.
        for statement in function.children:
            if statement is loop: break
            if statement.kind == "bind" and statement.value == bound.value: return None
            if statement.kind == "assign" and statement.children[0].value == bound.value: return None
        else: return None
        for param, argument in zip(function.attrs["params"], call.children[1:]):
            if param.value == bound.value:
                bound = argument
                break
    if bound.kind == "literal" and type(bound.value) is int: return bound.value
    return None


def _literal_loop_cost(function, loop, limit, call):
    """Price a single straight-line range in a scalar leaf, before lowering.

    Check the entire function, including statements outside the loop. A call
    could be a closure, an atomic operation or a cancellation point. Leave
    these and all other control flow on the ordinary unbounded path.
    """
    if loop.kind != "for" or len(loop.children) != 2: return UNBOUNDED_COST
    start = _range_bound(loop.children[0], function, loop, call)
    if start is None: return UNBOUNDED_COST
    end = _range_bound(loop.children[1], function, loop, call)
    if end is None: return UNBOUNDED_COST
    trips = end - start + int(bool(loop.attrs.get("inclusive")))
    # Restrict the estimate to tiny loops even when node weights are low.
    if not 1 <= trips <= 16: return UNBOUNDED_COST
    if function.attrs["return"] not in _SCALAR_ELEMENTS: return UNBOUNDED_COST
    if any(p.attrs["type"] not in _SCALAR_ELEMENTS or p.attrs.get("mutable") or p.attrs.get("readonly")
           or p.attrs.get("comptime") for p in function.attrs["params"]): return UNBOUNDED_COST
    # Charge the function, range and bounds once, then the comparison,
    # branch and increment on every iteration. Never expand the loop.
    cost = 4 + 3 * trips
    pending = [(node, 1) for node in function.children]
    while pending:
        node, weight = pending.pop()
        if node is loop:
            pending.extend((child, trips) for child in node.attrs["body"])
            continue
        if node.kind not in {"bind", "assign", "return", "name", "literal", "binary", "cast"}:
            return UNBOUNDED_COST
        # Equality can dispatch through a user implementation before the
        # type of a named constant is known here.
        if node.kind == "binary" and node.value not in {"+", "-", "*", "/", "%", "&", "|", "^", "<<", ">>"}:
            return UNBOUNDED_COST
        if node.kind == "assign": cost += weight * _OPERATOR_COST.get(node.value[:-1], 0)
        cost += weight * _node_cost(node)
        if cost >= limit: return cost
        pending.extend((child, weight) for child in node.children)
    return cost


def _nested(statement):
    kind = statement.kind
    if kind == "if": return [statement.attrs["body"], statement.attrs["else"]]
    if kind in {"while", "for", "unsafe", "with"}: return [statement.attrs["body"]]
    if kind == "match":
        branches = [arm.children for arm in statement.attrs["arms"]]
        if statement.attrs.get("wildcard"): branches.append(statement.attrs["else"])
        return branches
    return []


_NESTING = frozenset({"if", "while", "for", "unsafe", "with", "match"})  # the kinds _nested answers for
_SHORT_CIRCUIT = frozenset({"&&", "||", "and", "or", "catch"})


def _operands(expression):
    yield from expression.children
    yield from expression.attrs.get("fields", {}).values()


def _task_member(node, member):
    return (node.kind == "member" and node.value == member and node.children[0].kind == "name"
            and node.children[0].value == "task")


def _task_call(node, member, count):
    return node.kind == "call" and len(node.children) == count + 1 and _task_member(node.children[0], member)


_TIME_UNITS = {"nanos": 1, "millis": 1_000_000, "seconds": 1_000_000_000}  # nanoseconds in one


def _time_call(node, member, count):
    callee = node.children[0] if node.kind == "call" else None
    return (callee is not None and len(node.children) == count + 1 and callee.kind == "member" and callee.value == member
            and callee.children[0].kind == "name" and callee.children[0].value == "time")


# Attribute values of exactly these types hold no node, so the scan below skips them untested.
_SCAN_LEAVES = frozenset({Ty, bool, str, int, type(None)})


def _sets_deadline(program):
    """Whether any call in the program is time.cancel_after(scope, clock, ns): only then can a token hold a live deadline."""
    stack = [program]
    pop, extend, leaves = stack.pop, stack.extend, _SCAN_LEAVES
    while stack:
        node = pop()
        if isinstance(node, Node):
            children = node.children
            if children:
                if node.kind == "call" and len(children) == 4:  # _time_call(node, "cancel_after", 3), in its order
                    callee = children[0]
                    if (callee.kind == "member" and callee.value == "cancel_after" and callee.children[0].kind == "name"
                            and callee.children[0].value == "time"): return True
                extend(children)
            attrs = node.attrs
            if attrs:
                for value in attrs.values():
                    if type(value) in leaves: continue
                    if isinstance(value, list): extend(value)
                    elif isinstance(value, Node): stack.append(value)
                    elif isinstance(value, dict): extend(value.values())
        elif isinstance(node, list): extend(node)
    return False


# A live deadline is (deadline + 2) * 2 + clock; the cap keeps it inside i64
# (2**61 ns is 73 years past the clock's origin).
_LIVE_DEADLINE_CAP = 2 ** 61


def _try_of(node, kind):
    return node.kind == "prefix" and node.value == "try" and node.children[0].kind == kind


def _state(token, value):
    """A task.Cancel constant; only this module converts a u8 to the nominal type."""
    return Node("cast", token, None, [Node("literal", token, value)], {"type": TASK_CANCEL, "task_internal": True})


def _requests(node):
    """Whether a statement of a scope body calls task.request_cancel, outside nested task_scope blocks."""
    if not isinstance(node, Node) or node.kind == "task_scope": return False
    if _task_call(node, "request_cancel", 1): return True
    return any(_requests(child) for child in _operands(node)) or any(_requests(s) for inner in _nested(node) for s in inner)


class _Scope:
    def __init__(self, name, fail_fast, flag, outer):
        self.name, self.fail_fast, self.flag, self.outer = name, fail_fast, flag, outer
        self.submissions = set()  # scoped core:work submissions
        self.numbers = {}  # handle name -> the number of its spawn in the program
        self.handles = {}  # handle name -> joined explicitly; insertion order is spawn order
        self.fallible = []  # per top-level spawn, in order: whether its callee can fail
        self.spawned = 0
        self.probed_first = False  # the first update binds the flag, so it needs no false initializer
        self.tokens = []  # (name, its bind) of task.cancel_token(this scope) bindings still in scope, refreshed after each flag update
        self.spawn_sites = {}  # handle name -> its spawn token, where the closing-brace join reports
        self.joined_as_value = set()  # handles whose explicit join is used as a value, so a void handle keeps E!void
        self.observed = False  # a cancel token reads the flag, so the last spawn updates it too
        self.parallel = []  # handles a native threaded build may run on a pool worker, not yet waited for
        self.last_parallel = False
        self.on_caller = None  # why the last spawn does not go to the pool
        self.executor = None  # the local that holds the executor; None for task.sequential(), which never uses the pool
        self.batch_estimate = 1  # pooled spawns expected in the current run of consecutive spawns
        self.literal_bounds = False  # may use literal arguments as loop bounds in this batch
        self.requests = False  # the body calls task.request_cancel(this scope), so the flag exists from the first line
        self.first_requested = None  # ordinal of the first spawn after a request: it and later spawns test the flag
        self.deadline = None  # (clock, deadline, expired, live) local names once time.cancel_after(this scope, ...) ran

    def updaters(self):
        """Indices of the spawns whose failure can cancel a later spawn or a token read: they set the scope flag."""
        if not self.fail_fast: return []
        spawns = self.fallible if self.observed else self.fallible[:-1]
        return [i for i, fallible in enumerate(spawns) if fallible]

    def live_tokens(self):
        scope, names = self, set()
        while scope is not None:
            names.update(name for name, _ in scope.tokens)
            scope = scope.outer
        return names

    def submission_scope(self, name):
        if name in self.submissions: return self
        return self.outer.submission_scope(name) if self.outer is not None else None

    def owns(self, name):
        """Whether name is a scope or a handle of this block or of one around it."""
        return name == self.name or name in self.handles or (self.outer is not None and self.outer.owns(name))


def _opens_scope(function):
    pending = list(function.children)
    while pending:
        node = pending.pop()
        kind = node.kind
        if kind == "task_scope": return True
        if node.children: pending.extend(node.children)
        if kind in _NESTING:
            for inner in _nested(node): pending.extend(inner)
    return False


class _Rewriter:
    def __init__(self, program):
        self.program = program
        self.functions = {n.value: n for n in program.children if n.kind == "fn"}
        self.team_operations = {
            name: source_name(name) for name, function in self.functions.items()
            if source_name(name) in {"submit", "finish"} and core_module_path(function.token) == "work"
        }
        self.methods = {}  # name of a trait method -> its bodies: the type that picks one is not known yet
        for name, function in self.functions.items():
            if "trait_impl" in function.attrs: self.methods.setdefault(name.rsplit("__", 1)[-1], []).append(function)
        self.written = {}  # a function with a scope, as it was before this pass rewrote it
        self.wrappers = {}
        self.count = 0
        self.tasks = 0
        self.conditional = False
        self.helpers = {}
        self.refused_joins = []
        self.live_deadlines = None  # whether the program arms a deadline; None until arms_deadline is asked
        # task.Error, where the module loader read it.
        self.enum = next((n.value for n in program.children if n.kind == "enum" and _bundled_module(n.token) == "compiler.task"), None)

    def run(self):
        for declaration in self.functions.values():
            if _opens_scope(declaration): self.written[declaration.value] = deepcopy(declaration)
        for declaration in list(self.program.children):
            if declaration.kind in {"fn", "test"} and declaration.children:
                self.count = 0  # the locals of a scope have its number, and only one function sees them
                self.statements(declaration.children, None, True)
        if self.tasks: self.program.attrs["spawns"] = True  # ir.py leaves out the passes that look for a spawn
        self.program.children.extend(self.wrappers.values())
        self.program.children.extend(self.helpers.values())

    def task_error(self, returned, name, site, cancellable):
        """The enum of the handle of a task that returns this type.

        A task that cannot fail takes task.Error. One with an enum of its own keeps
        it; when the scope can end the task early, that enum includes task.Error."""
        if returned.name != "error": return Ty(self.enum)
        error = returned.size
        if not cancellable or self.includes(error.name, {error.name}): return error
        raise Fault("E311", f"The task can end before it runs, and error {error.name.rsplit('__', 1)[-1]} of {name.rsplit('__', 1)[-1]} "
                    "does not include task.Error", site,
                    f"Add include task.Error to error {error.name.rsplit('__', 1)[-1]}.")

    def includes(self, name, seen):
        if name == self.enum: return True
        enum = next((n for n in self.program.children if n.kind == "enum" and n.value == name), None)
        for node in enum.children if enum is not None else ():
            if node.kind == "include" and node.attrs["type"].name not in seen:
                seen.add(node.attrs["type"].name)
                if self.includes(node.attrs["type"].name, seen): return True
        return False

    def failure(self, token, error, message):
        """return fail(E.Cancelled), for the message of that variant."""
        value = Node("call", token, children=[Node("member", token, _VARIANTS[message], [Node("name", token, error.name)])])
        return Node("return", token, children=[Node("call", token, children=[Node("name", token, "fail"), value])])

    def statements(self, body, scope, top, shadow=frozenset()):
        after, before = {}, {}
        shadow = set(shadow)
        previous_spawn = False
        for index, statement in enumerate(body):
            if scope is not None and not statement.attrs.get("task_follow_up"):
                self.reject_token_writes(statement, scope.live_tokens() - shadow)
            spawn_bind = statement.kind == "bind" and _try_of(statement.children[0], "spawn")
            # Remember the original form: the previous bind has already been
            # rewritten to a call and no longer looks like a spawn.
            if top and scope is not None and spawn_bind and not previous_spawn:
                scope.batch_estimate, scope.literal_bounds = self.batch_estimate(body, index)
            previous_spawn = spawn_bind
            if top and scope is not None and scope.parallel and not spawn_bind:
                statement.attrs["task_wait"] = scope.parallel  # every pending task ends before any later statement can exit
                scope.parallel = []
            if statement.kind == "bind" and self.team_operation(statement.children[0]) == "submit":
                if scope is None or not top or statement.attrs["mutable"]:
                    raise Fault("E303", "work.submit requires a let binding at the top level of a task_scope", statement.token)
                call = statement.children[0]
                call.children[1:] = [self.expression(arg, scope, top) for arg in call.children[1:]]
                scope.submissions.add(statement.value)
                call.attrs["team_scope_checked"] = True
                continue
            if statement.kind == "expr" and _task_call(statement.children[0], "request_cancel", 1):
                body[index], after[index] = self.request_cancel(statement, scope)
                if "task_wait" in statement.attrs: body[index].attrs["task_wait"] = statement.attrs["task_wait"]
                continue
            if statement.kind == "expr" and _time_call(statement.children[0], "cancel_after", 3):
                self.live_deadlines = True  # this call leaves the tree here, so arms_deadline could not find it later
                body[index], after[index] = self.cancel_after(statement, scope, top)
                if "task_wait" in statement.attrs: body[index].attrs["task_wait"] = statement.attrs["task_wait"]
                continue
            if not top and statement.kind == "bind": shadow.add(statement.value)
            if statement.kind == "bind" and _task_call(statement.children[0], "cancel_token", 1):
                self.cancel_token(statement, scope, top)
                continue
            if top and scope is not None and statement.kind == "bind":  # a later binding of the name ends the token
                scope.tokens = [entry for entry in scope.tokens if entry[0] != statement.value]
            if statement.kind == "expr" and _try_of(statement.children[0], "task_scope"):
                body[index] = self.scope(statement.children[0].children[0], scope)
                if "task_wait" in statement.attrs: body[index].attrs["task_wait"] = statement.attrs["task_wait"]
                continue
            if statement.kind == "bind" and _try_of(statement.children[0], "spawn"):
                spawn = statement.children[0].children[0]
                if scope is None or not top:
                    self.misplaced_spawn(spawn, scope)
                self.check_scope_name(spawn, scope)
                call = spawn.children[0]
                call.children[1:] = [self.expression(argument, scope, top) for argument in call.children[1:]]
                if scope.deadline is not None: before[index] = self.refresh_deadline(scope, statement.token)
                statement.children[0], probe = self.spawn(spawn, scope, statement.value)
                if scope.deadline is not None: statement.children[0] = self.deadline_gate(statement.children[0], scope)
                self.tasks += 1
                scope.numbers[statement.value] = self.tasks
                statement.children[0].attrs["task_spawn"] = (statement.value, self.tasks)  # semantics/task_loans.py
                if scope.on_caller is not None: statement.attrs["on_caller"] = scope.on_caller  # semantics/task_report.py
                if scope.parallel and any(_can_fail(argument) for argument in call.children[1:]):
                    statement.attrs["task_wait"] = scope.parallel  # an argument that fails leaves the block before they ran
                    scope.parallel = []
                if scope.last_parallel and probe is None:
                    statement.attrs["task_parallel"] = scope.executor
                    scope.parallel = [*scope.parallel, statement.value]
                scope.handles[statement.value] = False
                scope.spawn_sites[statement.value] = spawn.token
                follow = [self.probe(statement, scope, probe)] if probe is not None else []
                if scope.spawned - 1 in scope.updaters():
                    for name, bind in scope.tokens:
                        bind.attrs["mutable"] = True
                        follow.append(Node("assign", statement.token, "=", [Node("name", statement.token, name), self.token_value(scope, statement.token)]))
                for node in follow: node.attrs["task_follow_up"] = True
                if follow: after[index] = follow
                continue
            statement.children = [self.expression(child, scope, top) for child in statement.children]
            if statement.kind in _NESTING:
                for inner in _nested(statement): self.statements(inner, scope, False, shadow)
        if not after and not before: return
        for index in sorted(set(after) | set(before), reverse=True):
            body[index + 1:index + 1] = after.get(index, [])
            body[index:index] = before.get(index, [])


    def reject_token_writes(self, statement, tokens):
        """A cancel token reads its scope's flag: only this pass refreshes it, user code never writes it."""
        if not tokens: return
        def visit(node):
            if not isinstance(node, Node): return
            target = None
            if node.kind == "assign": target = node.children[0]
            elif node.kind == "prefix" and node.value == "mut": target = node.children[0]
            while target is not None and target.kind in {"member", "index"} and target.children: target = target.children[0]
            if target is not None and target.kind == "name" and target.value in tokens:
                raise Fault("E110", f"Cannot mutate cancel token {target.value!r}", target.token,
                            "A task.Cancel binding follows its scope's cancellation flag; request cancellation with task.request_cancel(scope).")
            for child in _operands(node): visit(child)
        try: visit(statement)
        finally: visit = None  # it is in its own closure cell

    def request_cancel(self, statement, scope):
        """task.request_cancel(scope): set the scope flag and refresh its tokens (section 4)."""
        token = statement.token
        named = statement.children[0].children[1]
        if scope is None or named.kind != "name" or not scope.owns(named.value) or named.value in scope.handles:
            raise Fault("E300", "task.request_cancel names a task scope in lexical scope", token)
        if named.value != scope.name:
            raise Fault("E309", f"Only the innermost task scope can be cancelled, {scope.name}", token)
        follow = []
        for name, bind in scope.tokens:
            bind.attrs["mutable"] = True
            follow.append(Node("assign", token, "=", [Node("name", token, name), self.token_value(scope, token)], {"task_follow_up": True}))
        return Node("assign", token, "=", [Node("name", token, scope.flag), Node("literal", token, True)], {"task_follow_up": True}), follow

    def probe(self, statement, scope, sentinels):
        """flag = (handle catch 0) != (handle catch 1): two fallbacks differ only when the handle holds a failure."""
        token = statement.token
        fallback = lambda value: Node("binary", token, "catch", [Node("name", token, statement.value), Node("literal", token, value)])
        failed = Node("binary", token, "!=", [fallback(sentinels[0]), fallback(sentinels[1])])
        if scope.spawned - 1 == scope.updaters()[0] and not scope.requests:
            scope.probed_first = True
            return Node("bind", token, scope.flag, [failed], {"mutable": len(scope.updaters()) > 1, "type": None})
        return Node("assign", token, "=", [Node("name", token, scope.flag), failed])

    def misplaced_spawn(self, spawn, scope):
        if scope is None:
            raise Fault("E300", "spawn requires an enclosing task_scope block", spawn.token)
        raise Fault("E309", "A spawned task is bound with let at the top level of its task_scope block",
                    spawn.token, "Name each task: a list of tasks, Buffer(Task(T)), does not exist yet.")

    def check_scope_name(self, spawn, scope):
        if spawn.value == scope.name: return
        outer = scope.outer
        while outer is not None and outer.name != spawn.value: outer = outer.outer
        if outer is None:
            raise Fault("E300", f"spawn names {spawn.value}, which is not a task scope in lexical scope", spawn.token)
        raise Fault("E309", f"spawn starts a task only in the innermost task scope, {scope.name}", spawn.token)

    def cancel_token(self, statement, scope, top):
        named = statement.children[0].children[1]
        target = scope
        while target is not None and not (named.kind == "name" and named.value == target.name): target = target.outer
        if target is None:
            raise Fault("E300", "task.cancel_token names a task scope in lexical scope", statement.token)
        if target is not scope or not top or statement.attrs.get("type") is not None:
            raise Fault("E309", "task.cancel_token(scope) is bound with let at the top level of that scope's block",
                        statement.token)
        if statement.attrs.get("mutable"):
            raise Fault("E110", f"Cancel token {statement.value!r} is read-only", statement.token,
                        "Bind it with let; task.request_cancel(scope) is how a scope is cancelled.")
        statement.children[0] = self.token_value(scope, statement.token)
        statement.attrs["task_cancel_token"] = True
        scope.tokens.append((statement.value, statement))

    def helper(self, name, params, result, body):
        if name not in self.helpers:
            token = made_token(self.program)
            self.helpers[name] = Node("fn", token, name, body(token),
                                      {"params": [Node("param", token, p, attrs={"type": t, "mutable": False, "comptime": False}) for p, t in params],
                                       "return": result, "using": None, "constraints": [],
                                       "compiler_helper": True})  # its token is no place in a source file that wrote it
        return name

    def never_cancelled(self, token):
        """task.never_cancelled(): the state that never reads cancelled (P12)."""
        name = self.helper("__task_never_cancelled", [], TASK_CANCEL,
                           lambda t: [Node("return", t, children=[_state(t, 0)])])
        return Node("call", token, children=[Node("name", token, name)])

    def token_value(self, scope, token):
        """The live state a token of scope reads: cancelled once a fail_fast failure set the flag."""
        flagged = scope.requests or any(i < scope.spawned for i in scope.updaters())
        if scope.deadline is not None:
            name = self.helper("__task_deadline_state", [("flag", BOOL), ("expired", BOOL), ("live", TASK_CANCEL)], TASK_CANCEL, lambda t: [
                Node("if", t, children=[Node("name", t, "expired")], attrs={"else": [], "body": [Node("return", t, children=[_state(t, 2)])]}),
                Node("if", t, children=[Node("name", t, "flag")], attrs={"else": [], "body": [Node("return", t, children=[_state(t, 1)])]}),
                Node("return", t, children=[Node("name", t, "live")])])
            flag = Node("name", token, scope.flag) if flagged else Node("literal", token, False)
            return Node("call", token, children=[Node("name", token, name), flag, Node("name", token, scope.deadline[2]),
                                                 Node("name", token, scope.deadline[3])])
        if not flagged: return self.never_cancelled(token)
        name = self.helper("__task_cancel_state", [("flag", BOOL)], TASK_CANCEL, lambda t: [
            Node("if", t, children=[Node("name", t, "flag")], attrs={"else": [], "body": [Node("return", t, children=[_state(t, 1)])]}),
            Node("return", t, children=[_state(t, 0)])])
        return Node("call", token, children=[Node("name", token, name), Node("name", token, scope.flag)])

    def arms_deadline(self):
        """Whether any call of the program as written is time.cancel_after(scope, clock, span).

        Only the first task.check asks, so a program this pass rewrites without one is never
        scanned. By then the tree is partly rewritten, and the scan of what is left still
        answers for the program as written: the one rewrite that takes such a call out of the
        tree is the cancel_after statement, which statements() records before it does; every
        other form keeps its operands or drops only names, and no generated node is such a call."""
        if self.live_deadlines is None: self.live_deadlines = _sets_deadline(self.program)
        return self.live_deadlines

    def check(self, node):
        """task.check(cancel) -> task.Error!void: an explicit cancellation point (section 4).

        When the program arms a deadline somewhere, a token can hold one that is
        still running, and the check reads that token's clock against it, so a
        long task notices the deadline passing. Tokens without a deadline (0)
        return before any clock read; programs without time.cancel_after keep
        the plain state test."""
        error = Ty(self.enum)
        live = self.arms_deadline()
        def body(t):
            raw = lambda: Node("cast", t, None, [Node("name", t, "cancel")], {"type": Ty("i64"), "task_internal": True})
            name = lambda text: Node("name", t, text)
            literal = lambda value: Node("literal", t, value)
            fail = lambda message: self.failure(t, error, message)
            when = lambda condition, then: Node("if", t, children=[condition], attrs={"else": [], "body": then})
            state = lambda value, message: when(Node("binary", t, "==", [raw(), literal(value)]), [fail(message)])
            if not live:
                return [state(1, CANCELLED), state(2, DEADLINE), Node("return", t)]
            bind = lambda text, value: Node("bind", t, text, [value], {"mutable": False, "type": None})
            binary = lambda op, left, right: Node("binary", t, op, [left, right])
            clock_now = Node("call", t, children=[name("__time_monotonic_ns")])
            return [
                when(binary("==", raw(), literal(0)), [Node("return", t)]),
                state(1, CANCELLED), state(2, DEADLINE),
                bind("half", binary("/", raw(), literal(2))),
                bind("deadline", binary("-", name("half"), literal(2))),
                when(binary("==", binary("-", raw(), binary("*", name("half"), literal(2))), literal(1)), [
                    when(binary(">=", clock_now, name("deadline")), [fail(DEADLINE)]),
                    Node("return", t)]),
                when(binary("<=", name("deadline"), literal(0)), [fail(DEADLINE)]),  # the test clock always reads 0
                Node("return", t)]
        helper = "__task_check_live" if live else "__task_check"
        name = self.helper(helper, [("cancel", TASK_CANCEL)], Ty("error", Ty("void"), error), body)
        return Node("call", node.token, children=[Node("name", node.token, name), node.children[1]])

    def live_deadline(self, token, clock, deadline):
        """The token state of a deadline still running: (deadline + 2) * 2 + the raw clock, deadline clamped to [0, cap]."""
        def body(t):
            to_i64 = Node("cast", t, None, [Node("cast", t, None, [Node("name", t, "clock")], {"type": Ty("u8"), "task_internal": True})],
                          {"type": Ty("i64"), "task_internal": True})
            encode = lambda value: Node("return", t, children=[Node("cast", t, None, [Node("binary", t, "+", [value, Node("name", t, "raw")])],
                                                                    {"type": TASK_CANCEL, "task_internal": True})])
            when = lambda condition, then: Node("if", t, children=[condition], attrs={"else": [], "body": [then]})
            deadline_name = Node("name", t, "deadline")
            return [
                Node("bind", t, "raw", [to_i64], {"mutable": False, "type": None}),
                when(Node("binary", t, "<", [Node("name", t, "deadline"), Node("literal", t, 0)]), encode(Node("literal", t, 4))),
                when(Node("binary", t, ">", [Node("name", t, "deadline"), Node("literal", t, _LIVE_DEADLINE_CAP)]),
                     encode(Node("literal", t, (_LIVE_DEADLINE_CAP + 2) * 2))),
                encode(Node("binary", t, "*", [Node("binary", t, "+", [deadline_name, Node("literal", t, 2)]), Node("literal", t, 2)]))]
        name = self.helper("__task_live_deadline", [("clock", TIME_CLOCK), ("deadline", Ty("i64"))], TASK_CANCEL, body)
        return Node("call", token, children=[Node("name", token, name), clock, deadline])

    def team_operation(self, node):
        if node.kind != "call" or node.attrs.get("team_scope_checked") or node.children[0].kind != "name": return None
        return self.team_operations.get(node.children[0].value)

    def expression(self, node, scope, top):
        # The forms below are tested in one fixed order. A node's kind and, for a call, its
        # task.member(count) shape decide which of them can match, so the others are skipped.
        attrs = node.attrs
        if attrs and attrs.get("team_scope_checked"): return node  # The IR cleanup pass checks the lowered program again.
        kind = node.kind
        operations = self.team_operations
        if operations and kind == "call" and self.team_operation(node) == "finish":
            operand = node.children[1] if len(node.children) == 2 else None
            pending = operand.children[0] if operand is not None and operand.kind == "prefix" and operand.value == "move" else None
            if (scope is None or not top or self.conditional or pending is None
                    or pending.kind != "name" or pending.value not in scope.submissions):
                raise Fault("E303", "work.finish consumes a submission in its enclosing task_scope", node.token)
            node.attrs["team_scope_checked"] = True
            return node
        if kind == "name":
            if operations and node.value in operations:
                raise Fault("E303", "Use work.submit and work.finish on a named submission in its task_scope", node.token)
            if scope is not None:
                if scope.submission_scope(node.value) is not None:
                    raise Fault("E303", f"{node.value} cannot leave its task_scope block", node.token,
                                "Borrow its jobs by ref or restore the team with work.finish(move submission).")
                if scope.owns(node.value):
                    raise Fault("E303", f"{node.value} cannot leave its task_scope block", node.token,
                                "A scope is named only by spawn; a handle is consumed only by task.join(move handle).")
        elif kind == "call":
            callee = node.children[0]
            namespace = callee.children[0] if callee.kind == "member" else None
            if namespace is not None and namespace.kind == "name":
                if namespace.value == "task":
                    form = self.task_form(node, callee.value, len(node.children) - 1, scope, top)
                    if form is not None: return form
                elif namespace.value == "time":
                    return self.time_form(node, scope, top)
        elif kind == "prefix":
            if scope is not None and node.value == "ref":
                field = node.children[0]
                if (field.kind == "member" and field.value == "jobs" and field.children[0].kind == "name"
                        and scope.submission_scope(field.children[0].value) is not None):
                    return node  # The ordinary origins pass checks every worker loan of the field.
        elif kind == "task_scope":
            raise Fault("E306", "The result of a task_scope block is ignored", node.token, "Write try task_scope.")
        elif kind == "spawn":
            if scope is None: self.misplaced_spawn(node, scope)
            raise Fault("E151", "spawn is error-valued", node.token, "Bind the task with let name = try spawn scope, f(...).")
        children = node.children
        if kind == "binary" and node.value in _SHORT_CIRCUIT:
            outer = self.conditional
            first = self.expression(children[0], scope, top)
            self.conditional = True  # a join there does not end the task on every path
            node.children = [first, *(self.expression(child, scope, top) for child in children[1:])]
            self.conditional = outer
        elif children:
            expression = self.expression
            node.children = [expression(child, scope, top) for child in children]
        else:
            node.children = []
        if attrs:
            fields = attrs.get("fields")
            if fields:
                for name in fields: fields[name] = self.expression(fields[name], scope, top)
        return node

    def task_form(self, node, member, count, scope, top):
        """What the call task.member(count arguments) becomes, or None when it is no compiler form."""
        if count == 0:
            if member == "never_cancelled": return self.never_cancelled(node.token)
            if member == "sequential": return self.sequential(node.token)
            if member == "parallel":
                raise Fault("E309", "task.parallel takes the Host capability: task.parallel(host)", node.token,
                            "Declare fn main(host: Host) and pass host; task.sequential() needs no capability.")
            return None
        if count != 1: return None
        if member == "parallel": return self.parallel(node.token, self.expression(node.children[1], scope, top))
        if member == "cancel_token":
            raise Fault("E309", "task.cancel_token(scope) is bound with let at the top level of that scope's block", node.token)
        if member == "request_cancel":
            raise Fault("E309", "task.request_cancel(scope) is a statement of a task_scope block", node.token)
        if member == "check":
            node.children[1] = self.expression(node.children[1], scope, top)
            return self.check(node)
        if member == "join":
            operand = node.children[1]
            handle = operand.children[0] if operand.kind == "prefix" and operand.value == "move" else None
            if scope is None or handle is None or handle.kind != "name" or handle.value not in scope.handles:
                refused = Fault("E303", NOT_A_HANDLE, node.token)
                if scope is None or handle is None or handle.kind != "name" or scope.owns(handle.value): raise refused
                # The value of this name can have an error of its own: the checker knows (Checker.refuse_join).
                node.attrs["join_of"] = handle.value
                self.refused_joins.append(refused.diagnostic)
                return node
            if not top:
                raise Fault("E309", "A task is joined at the top level of its task_scope block", node.token)
            scope.handles[handle.value] = True
            if not self.conditional: operand.attrs["task_join"] = scope.numbers[handle.value]
            return operand
        return None

    def scope(self, node, outer):
        token = node.token
        init = node.children[0]
        if not (_task_call(init, "scope", 2) and init.children[2].kind == "member" and init.children[2].value in {"fail_fast", "join_all"}
                and _task_member(init.children[2].children[0], "Policy")):
            raise Fault("E309", "A task scope is task.scope(executor, task.Policy.fail_fast or task.Policy.join_all)",
                        init.token, "An executor is task.sequential(), task.parallel(host) or a task.Executor value.")
        body = node.attrs["body"]
        self.check_exits(body, False)
        self.count += 1
        scope = _Scope(node.value, init.children[2].value == "fail_fast", f"{FLAG}_{self.count}", outer)
        executor = []
        if not _task_call(init.children[1], "sequential", 0):
            scope.executor = f"__task_executor_{self.count}"
            executor = [Node("bind", token, scope.executor, [self.expression(init.children[1], outer, False)], {"mutable": False, "type": TASK_EXECUTOR})]
        scope.fallible = [self.spawn_fallible(s.children[0].children[0]) for s in body
                          if s.kind == "bind" and _try_of(s.children[0], "spawn")]
        scope.joined_as_value = self.joins_used_as_values(body)
        scope.observed = any(s.kind == "bind" and _task_call(s.children[0], "cancel_token", 1) for s in body)
        spawns = 0
        for statement in body:
            if _requests(statement):
                scope.requests, scope.first_requested = True, spawns
                break
            if statement.kind == "bind" and _try_of(statement.children[0], "spawn"): spawns += 1
        self.statements(body, scope, True)
        site = scope.spawn_sites
        joins = [Node("expr", site[name], children=[Node("prefix", site[name], "try", [Node("prefix", site[name], "move", [Node("name", site[name], name)])])],
                      attrs={"task_follow_up": True})
                 for name, joined in scope.handles.items() if not joined]
        if scope.parallel:
            if not joins: raise AssertionError("a pending parallel task has no join")
            joins[0].attrs["task_wait"] = scope.parallel
        flag = [Node("bind", token, scope.flag, [Node("literal", token, False)], {"mutable": True, "type": None})] if (scope.updaters() or scope.requests) and not scope.probed_first else []
        return Node("if", token, children=[Node("literal", token, True)], attrs={
            "body": [*executor, *flag, *body, *joins], "else": [], "match_scope": True,
            "task_join_all": not scope.fail_fast and not scope.requests and not scope.observed,
            "task_worker_deadline": scope.deadline is not None and not scope.fail_fast and not scope.requests,
        })

    def clock(self, token, value):
        name = self.helper(f"__time_clock_{value}", [], TIME_CLOCK, lambda t: [Node("return", t, children=[
            Node("cast", t, None, [Node("literal", t, value)], {"type": TIME_CLOCK, "task_internal": True})])])
        return Node("call", token, children=[Node("name", token, name)])

    def instant(self, token, clock):
        """time.now(clock) -> time.Instant: a reading of the clock."""
        I64 = Ty("i64")
        name = self.helper("__time_instant_now", [("clock", TIME_CLOCK)], TIME_INSTANT, lambda t: [
            Node("bind", t, "nanos", [self.now(t, Node("name", t, "clock"))], {"mutable": False, "type": I64}),
            Node("return", t, children=[Node("cast", t, None, [Node("name", t, "nanos")], {"type": TIME_INSTANT, "task_internal": True})])])
        return Node("call", token, children=[Node("name", token, name), clock])

    def duration_from(self, token, unit, count):
        """time.from_nanos, from_millis, from_seconds(count: i64) -> time.Duration; a span past the i64 range of nanoseconds traps."""
        I64 = Ty("i64")
        def body(t):
            nanos = Node("name", t, "count")
            if _TIME_UNITS[unit] != 1: nanos = Node("binary", t, "*", [nanos, Node("literal", t, _TIME_UNITS[unit])])
            return [Node("bind", t, "nanos", [nanos], {"mutable": False, "type": I64}),
                    Node("return", t, children=[Node("cast", t, None, [Node("name", t, "nanos")], {"type": TIME_DURATION, "task_internal": True})])]
        name = self.helper(f"__time_duration_from_{unit}", [("count", I64)], TIME_DURATION, body)
        return Node("call", token, children=[Node("name", token, name), count])

    def duration_as(self, token, unit, span):
        """time.as_nanos, as_millis, as_seconds(span: time.Duration) -> i64, truncated toward zero."""
        I64 = Ty("i64")
        def body(t):
            nanos = Node("cast", t, None, [Node("name", t, "span")], {"type": I64, "task_internal": True})
            if _TIME_UNITS[unit] == 1: return [Node("return", t, children=[nanos])]
            return [Node("bind", t, "nanos", [nanos], {"mutable": False, "type": I64}),
                    Node("return", t, children=[Node("binary", t, "/", [Node("name", t, "nanos"), Node("literal", t, _TIME_UNITS[unit])])])]
        name = self.helper(f"__time_duration_as_{unit}", [("span", TIME_DURATION)], I64, body)
        return Node("call", token, children=[Node("name", token, name), span])

    def now(self, token, clock):
        """The clock as i64 inside this module: monotonic nanoseconds of the host clock; the test clock always reads 0."""
        def body(t):
            raw = Node("cast", t, None, [Node("name", t, "clock")], {"type": Ty("u8"), "task_internal": True})
            host = Node("call", t, children=[Node("name", t, "__time_monotonic_ns")])
            return [Node("if", t, children=[Node("binary", t, "==", [raw, Node("literal", t, 1)])],
                         attrs={"else": [], "body": [Node("return", t, children=[host])]}),
                    Node("return", t, children=[Node("cast", t, None, [Node("literal", t, 0)], {"type": Ty("i64")})])]
        name = self.helper("__time_now", [("clock", TIME_CLOCK)], Ty("i64"), body)
        return Node("call", token, children=[Node("name", token, name), clock])

    def since_epoch(self, token, clock):
        """time.since_epoch(clock) -> time.Duration: the wall clock of the host, the span since 1970-01-01 UTC; the test clock reads 0."""
        def body(t):
            raw = Node("cast", t, None, [Node("name", t, "clock")], {"type": Ty("u8"), "task_internal": True})
            wall = Node("cast", t, None, [Node("call", t, children=[Node("name", t, "__time_wall_ns")])], {"type": TIME_DURATION, "task_internal": True})
            zero = Node("cast", t, None, [Node("cast", t, None, [Node("literal", t, 0)], {"type": Ty("i64")})], {"type": TIME_DURATION, "task_internal": True})
            return [Node("if", t, children=[Node("binary", t, "==", [raw, Node("literal", t, 1)])],
                         attrs={"else": [], "body": [Node("return", t, children=[wall])]}),
                    Node("return", t, children=[zero])]
        name = self.helper("__time_since_epoch", [("clock", TIME_CLOCK)], TIME_DURATION, body)
        return Node("call", token, children=[Node("name", token, name), clock])

    def sleep(self, token, clock, span):
        """time.sleep(clock, span): wait at least span on the host clock; a span of zero or less returns at once, and the test clock never waits."""
        def body(t):
            raw = Node("cast", t, None, [Node("name", t, "clock")], {"type": Ty("u8"), "task_internal": True})
            I64 = Ty("i64")
            name = lambda value: Node("name", t, value)
            clock_now = lambda: Node("call", t, children=[name("__time_monotonic_ns")])
            nanos = Node("cast", t, None, [name("span")], {"type": I64, "task_internal": True})
            # A host may wake early (a millisecond timer, a signal): sleep again for what is left.
            left = Node("binary", t, "-", [name("nanos"), Node("binary", t, "-", [clock_now(), name("start")])])
            loop = Node("while", t, children=[Node("binary", t, ">", [name("left"), Node("literal", t, 0)])],
                        attrs={"body": [Node("expr", t, children=[Node("call", t, children=[name("__time_sleep_ns"), name("left")])]),
                                        Node("assign", t, "=", [name("left"), left])]})
            wait = [Node("bind", t, "nanos", [nanos], {"mutable": False, "type": I64}),
                    Node("bind", t, "start", [clock_now()], {"mutable": False, "type": I64}),
                    Node("bind", t, "left", [name("nanos")], {"mutable": True, "type": I64}), loop]
            positive = Node("binary", t, ">", [name("nanos"), Node("literal", t, 0)])
            guarded = [wait[0], Node("if", t, children=[positive], attrs={"else": [], "body": wait[1:]})]
            return [Node("if", t, children=[Node("binary", t, "==", [raw, Node("literal", t, 1)])],
                         attrs={"else": [], "body": guarded})]
        name = self.helper("__time_sleep", [("clock", TIME_CLOCK), ("span", TIME_DURATION)], VOID, body)
        return Node("call", token, children=[Node("name", token, name), clock, span])

    def host_type(self, token, use):
        """The Host record of core.host."""
        for declaration in self.program.children:
            if is_host(declaration): return Ty(declaration.value)
        raise Fault("E309", f"{use}(host) needs the Host capability", token,
                    f"Declare fn main(host: Host) and pass host to {use}.")

    def from_host(self, token, host, use, helper, ty):
        """A value of type ty, 1 at run time, that only a holder of the Host token can make. It borrows the token."""
        host_type = Ty("ref", self.host_type(token, use))
        name = self.helper(helper, [("host", host_type)], ty, lambda t: [Node("return", t, children=[
            Node("cast", t, None, [Node("literal", t, 1)], {"type": ty, "task_internal": True})])])
        if not (host.kind == "prefix" and host.value == "ref"): host = Node("prefix", host.token, "ref", [host])
        return Node("call", token, children=[Node("name", token, name), host])

    def host_clock(self, token, host):
        """time.monotonic(host): the host clock is authority."""
        return self.from_host(token, host, "time.monotonic", "__time_monotonic", TIME_CLOCK)

    def sequential(self, token):
        """task.sequential(): the executor that runs each task at its spawn."""
        name = self.helper("__task_sequential", [], TASK_EXECUTOR, lambda t: [Node("return", t, children=[
            Node("cast", t, None, [Node("literal", t, 0)], {"type": TASK_EXECUTOR, "task_internal": True})])])
        return Node("call", token, children=[Node("name", token, name)])

    def parallel(self, token, host):
        """task.parallel(host): the right to use threads is authority, and the executor carries it."""
        return self.from_host(token, host, "task.parallel", "__task_parallel", TASK_EXECUTOR)

    def time_form(self, node, scope, top):
        token = node.token
        if _time_call(node, "monotonic", 0):
            raise Fault("E309", "time.monotonic takes the Host capability: time.monotonic(host)", token,
                        "Declare fn main(host: Host) and pass host; time.test_clock() needs no capability.")
        if _time_call(node, "monotonic", 1): return self.host_clock(token, self.expression(node.children[1], scope, top))
        if _time_call(node, "test_clock", 0): return self.clock(token, 0)
        if _time_call(node, "now", 1): return self.instant(token, self.expression(node.children[1], scope, top))
        if _time_call(node, "since_epoch", 1): return self.since_epoch(token, self.expression(node.children[1], scope, top))
        if _time_call(node, "sleep", 2):
            return self.sleep(token, self.expression(node.children[1], scope, top), self.expression(node.children[2], scope, top))
        for unit in _TIME_UNITS:
            if _time_call(node, f"from_{unit}", 1): return self.duration_from(token, unit, self.expression(node.children[1], scope, top))
            if _time_call(node, f"as_{unit}", 1): return self.duration_as(token, unit, self.expression(node.children[1], scope, top))
        if _time_call(node, "cancel_after", 3):
            raise Fault("E309", "time.cancel_after(scope, clock, span) is a statement at the top level of that scope's block", token)
        raise Fault("E309", f"time.{node.children[0].value} is not a function", token,
                    "The time functions are time.monotonic(host), time.test_clock, time.now, time.since_epoch, time.sleep, time.cancel_after, "
                    "time.from_nanos, from_millis, from_seconds and time.as_nanos, as_millis, as_seconds.")

    def cancel_after(self, statement, scope, top):
        """time.cancel_after(scope, clock, span): later spawns and token reads see "deadline exceeded" once now >= start + span."""
        token = statement.token
        call = statement.children[0]
        named = call.children[1]
        if scope is None or named.kind != "name" or not scope.owns(named.value) or named.value in scope.handles:
            raise Fault("E300", "time.cancel_after names a task scope in lexical scope", token)
        if named.value != scope.name or not top:
            raise Fault("E309", "time.cancel_after(scope, clock, span) is a statement at the top level of that scope's block", token)
        if scope.deadline is not None:
            raise Fault("E309", "A task scope has one deadline", token)
        self.count += 1
        names = (f"__task_clock_{self.count}", f"__task_deadline_{self.count}", f"__task_expired_{self.count}", f"__task_live_{self.count}")
        clock = self.expression(call.children[2], scope, top)
        span = self.duration_as(token, "nanos", self.expression(call.children[3], scope, top))
        bind = lambda name, value, mutable=False: Node("bind", token, name, [value], {"mutable": mutable, "type": None, "task_follow_up": True})
        start = Node("binary", token, "+", [self.now(token, Node("name", token, names[0])), span])
        first = bind(names[0], clock)
        live = self.live_deadline(token, Node("name", token, names[0]), Node("name", token, names[1]))
        follow = [bind(names[1], start), bind(names[3], live), bind(names[2], self.expired(scope, token, names), True)]
        scope.deadline = names
        for name, token_bind in scope.tokens:
            token_bind.attrs["mutable"] = True
            follow.append(Node("assign", token, "=", [Node("name", token, name), self.token_value(scope, token)], {"task_follow_up": True}))
        for node in (first, *follow):
            node.attrs["task_deadline_setup"] = True
        return first, follow

    def expired(self, scope, token, names=None):
        clock, deadline, _, _ = names or scope.deadline
        return Node("binary", token, ">=", [self.now(token, Node("name", token, clock)), Node("name", token, deadline)])

    def refresh_deadline(self, scope, token):
        """Before a spawn of a scope with a deadline: read the clock once and refresh its tokens."""
        update = [Node("assign", token, "=", [Node("name", token, scope.deadline[2]), self.expired(scope, token)], {"task_follow_up": True})]
        for name, token_bind in scope.tokens:
            token_bind.attrs["mutable"] = True
            update.append(Node("assign", token, "=", [Node("name", token, name), self.token_value(scope, token)], {"task_follow_up": True}))
        for node in update:
            node.attrs["task_deadline_refresh"] = True
        return update

    def deadline_gate(self, target, scope):
        """Wrap a spawn's call so an expired deadline fails it with "deadline exceeded" without running it."""
        token = target.token
        callee_name = target.children[0].value
        inner = next((w for w in self.wrappers.values() if w.value == callee_name), None) or self.functions[callee_name]
        error = self.task_error(inner.attrs["return"], callee_name, token, True)
        key = ("deadline", callee_name, error)
        if key not in self.wrappers:
            name = lambda text: Node("name", token, text)
            params = [Node("param", p.token, p.value, attrs=dict(p.attrs)) for p in inner.attrs["params"]]
            arguments = [name(p.value) if p.attrs.get("readonly") or
                         not (p.attrs["mutable"] or _owned(p.attrs["type"])) else
                         Node("prefix", token, "mut" if p.attrs["mutable"] else "move", [name(p.value)])
                         for p in params]
            result = inner.attrs["return"]
            value_type = result.elem if result.name == "error" else result
            call = Node("call", token, children=[name(inner.value), *arguments])
            if result.name == "error": call = Node("prefix", token, "try", [call])
            body = [Node("if", token, children=[name("__task_expired")], attrs={"else": [], "body": [
                self.failure(token, error, DEADLINE)]})]
            if value_type.name == "void":
                body += [Node("expr", token, children=[call]), Node("return", token)]
            else:
                body += [Node("bind", token, _VALUE, [call], {"mutable": False, "type": None}), Node("return", token, children=[_result(token, value_type)])]
            params.insert(0, Node("param", token, "__task_expired", attrs={"type": BOOL, "mutable": False, "comptime": False}))
            self.wrappers[key] = Node("fn", token, f"__task_spawn_deadline_{inner.value}", body,
                                      {"params": params, "return": Ty("error", value_type, error), "using": None,
                                       "constraints": [], "task_deadline_target": inner.value})
        return Node("call", token, children=[Node("name", token, self.wrappers[key].value), Node("name", token, scope.deadline[2]), *target.children[1:]])

    def check_exits(self, body, loops):
        """loops: labels of the loops inside the scope around body, or False outside any."""
        for statement in body:
            leaves = loops is False or (statement.value is not None and statement.value not in loops)
            if statement.kind == "return" or (statement.kind in {"break", "continue"} and leaves):
                raise Fault("E307", f"{statement.kind} cannot leave a task_scope block", statement.token,
                            "Assign to an outer mut binding and leave after the scope.")
            inner_loops = (*(loops or ()), statement.attrs.get("label")) if statement.kind in _LOOPS else loops
            for inner in _nested(statement): self.check_exits(inner, inner_loops)

    def called_function(self, call):
        """The function that a direct call names, else None."""
        if call.kind != "call" or call.children[0].kind != "name" or "names_local" in call.children[0].attrs: return None
        return self.functions.get(call.children[0].value)

    def spawn_fallible(self, spawn):
        call = spawn.children[0]
        callee = self.called_function(call)
        return callee is None or callee.attrs["return"].name == "error"

    def joins_used_as_values(self, body):
        """Handles joined anywhere but as a statement try task.join(move handle)."""
        used = set()
        def visit(node):
            if not isinstance(node, Node): return
            if _task_call(node, "join", 1):
                operand = node.children[1]
                if operand.kind == "prefix" and operand.children and operand.children[0].kind == "name": used.add(operand.children[0].value)
            for child in _operands(node): visit(child)
            for inner in _nested(node):
                for statement in inner: visit(statement)
        try:
            for statement in body:
                expression = statement.children[0] if statement.kind == "expr" and statement.children else None
                if expression is not None and expression.kind == "prefix" and expression.value == "try" and _task_call(expression.children[0], "join", 1):
                    continue
                visit(statement)
        finally:
            visit = None  # it is in its own closure cell
        return used

    def spawn(self, spawn, scope, handle=None):
        """The call a spawn becomes, and the catch sentinels that probe its handle afterwards, if any.

        Only a later spawn reads the flag, so a spawn with no fallible spawn
        before it skips the test and the last spawn skips the update. An integer
        or bool handle is probed in place, so the flag stays a plain local;
        another handle type passes the flag by mut to a tracking wrapper."""
        call = spawn.children[0]
        callee = self.called_function(call)
        if callee is None:
            raise Fault("E301", "spawn takes a direct call to a named function", call.token)
        if callee.attrs.get("dyn_params"):
            raise Fault("E171", "A borrowed trait view cannot be sent to a task", call.token)
        if any(p.attrs["comptime"] for p in callee.attrs["params"]):
            raise Fault("E309", "spawn takes only functions without comptime parameters", call.token)
        if len(call.children) - 1 != len(callee.attrs["params"]):
            raise Fault("E108", f"{callee.value} expects {len(callee.attrs['params'])} arguments, found {len(call.children) - 1}", call.token)
        if callee.attrs.get("using"):
            raise Fault("E302", f"{callee.value} declares using {callee.attrs['using']}: a task does not inherit with bindings",
                        call.token, "Pass the capability as an explicit argument.")
        fallible = callee.attrs["return"].name == "error"
        index = scope.spawned
        scope.spawned += 1
        checked = (scope.fail_fast and any(scope.fallible[:index])) or (scope.requests and index >= scope.first_requested)
        updates = index in scope.updaters()
        value_type = callee.attrs["return"].elem if fallible else callee.attrs["return"]
        signalled = updates and value_type.name == "void" and handle not in scope.joined_as_value
        probed = updates and (value_type.name in _PROBED or signalled)
        if signalled: mode = "signalled_checked" if checked else "signalled"
        elif probed: mode = "checked" if checked else "plain"
        else: mode = ("tracked_checked" if checked else "tracked") if updates else "checked" if checked else "plain"
        token = call.token
        if scope.executor is None: reason = SEQUENTIAL
        elif checked: reason = "a task before it can fail or cancel the scope, and then it does not run"
        elif mode != "plain" or updates: reason = "when it fails, a later task does not run"
        else: reason = self.why_on_caller(callee, call)
        if reason is None and self.small(callee, call, scope.batch_estimate, literal_bounds=scope.literal_bounds):
            reason = "it is so short that the pool costs more than it"
        scope.last_parallel = reason is None
        scope.on_caller = reason
        if mode == "plain" and fallible: target = call
        else:
            error = self.task_error(callee.attrs["return"], callee.value, token, checked)
            key = (callee.value, mode, error)
            if key not in self.wrappers: self.wrappers[key] = self.wrapper(callee, mode, fallible, error)
            flag = []
            if mode.startswith("tracked"): flag = [Node("prefix", token, "mut", [Node("name", token, scope.flag)])]
            elif mode in {"checked", "signalled_checked"}: flag = [Node("name", token, scope.flag)]
            target = Node("call", token, children=[Node("name", token, self.wrappers[key].value), *flag, *call.children[1:]])
        if not probed: return target, None
        return target, (False, True) if value_type.name == "bool" or signalled else (0, 1)

    def why_on_caller(self, callee, call):
        """Why this spawn may not run on a pool worker, or None when a worker gives the result of the sequential executor.

        An argument is copied into the task frame: a scalar or fixed array of scalars,
        a read-only view or ref, an owned value given as `move name` (the frame becomes
        its only owner), the address of a mut argument or capture (semantics/task_loans.py
        gives it to one task), or a ref fn argument.
        Every such task runs, also after another one failed, so what it writes is the same on
        every schedule. A result of any type moves out of the frame when the batch is waited for.
        What the task does is decided on the lowered program (semantics/drop_calls.py)."""
        for param, argument in zip(callee.attrs["params"], call.children[1:]):
            if param.attrs["mutable"] or param.attrs.get("readonly") or is_ref_fn_param(param): continue
            ty = param.attrs["type"]
            if _owned(ty) and not _scalar_array(ty) and not _moved_name(argument):
                return f"{param.value} is given a new value, not move of a local"
        return None

    def batch_estimate(self, body, start):
        """How many spawns of the run of consecutive spawns starting at start are expected on the
        pool. Any other top-level statement waits for the batch, so a run bounds it. Candidates are
        the parallel-safe direct calls; the cutoff falls as the batch grows, so the count is taken
        to its fixed point: start from every candidate and drop the ones below the cutoff of the
        current count until none drops. A conflict split or a flag update can still make the real
        batch smaller; the estimate does not see them. Also return whether this run
        permits literal argument substitution, so placement uses the same costs."""
        candidates = []
        literal_bounds = True
        for statement in body[start:]:
            call = _spawn_call(statement)
            if call is None: break
            callee = self.called_function(call)
            if callee is None or len(call.children) - 1 != len(callee.attrs["params"]): continue
            if any(p.attrs["comptime"] for p in callee.attrs["params"]) or self.why_on_caller(callee, call): continue
            # A mutable record may be a file or socket. The later guarded I/O
            # pass needs a complete group, even when its only peer is a tiny
            # computation. Keep the original static costs for the whole run.
            if any(p.attrs["mutable"] and _owned(p.attrs["type"]) for p in callee.attrs["params"]):
                literal_bounds = False
            candidates.append((callee, call))
        costs = [self.spawn_cost(fn, call, literal_bounds=literal_bounds) for fn, call in candidates]
        count = len(costs)
        while True:
            pooled = sum(cost >= submit_cost(count) for cost in costs)
            if pooled == count: return max(count, 1), literal_bounds
            count = pooled

    def spawn_cost(self, function, call, limit=TASK_SUBMIT_COST, *, literal_bounds=True):
        """static_cost of the spawned call. A ref fn argument adds its body or its function: the
        callee's own walk sees only a call to the parameter."""
        extra = []
        for param, argument in zip(function.attrs["params"], call.children[1:]):
            if not is_ref_fn_param(param): continue
            if argument.kind == "closure": extra.extend(argument.children)
            elif argument.kind == "name" and argument.value in self.functions: extra.append(self.functions[argument.value])
        return self.static_cost(function, extra, limit, call=call if literal_bounds else None)

    def small(self, function, call, batch=1, *, literal_bounds=True):
        """Whether the spawn's static cost is below submit_cost(batch), so running it at the spawn
        is cheaper than its share of a pool submission."""
        limit = submit_cost(batch)
        return self.spawn_cost(function, call, limit, literal_bounds=literal_bounds) < limit

    def static_cost(self, function, extra=(), limit=TASK_SUBMIT_COST, *, call=None):
        """Estimated cycles of one call and its callees. Recursion and loops other than
        one small literal range in a scalar leaf have unbounded cost."""
        cost, seen, pending = 0, set(), [function, *extra]
        while pending:
            node = pending.pop()
            if not isinstance(node, Node): continue
            if node.kind == "fn":
                if node.value in seen: return UNBOUNDED_COST  # recursion: the depth is not static
                seen.add(node.value)
                node = self.written.get(node.value, node)
            if node.kind in _LOOPS:
                if extra or len(seen) != 1: return UNBOUNDED_COST
                return _literal_loop_cost(self.written.get(function.value, function), node, limit, call)
            cost += _node_cost(node)
            if cost >= limit: return cost
            if (node.kind == "call" and node.children[0].kind in {"name", "member"} and node.children[0].value in self.functions
                    and node.children[0].value not in TASK_SAFE_INTRINSICS):
                pending.append(self.functions[node.children[0].value])  # x.name(...) reaches name like name(x, ...)
            elif node.kind == "call" and node.children[0].kind == "member": pending.extend(self.methods.get(node.children[0].value, ()))
            pending.extend(node.children)
            for key in ("body", "else"):
                pending.extend(node.attrs.get(key) or [])
            for arm in node.attrs.get("arms") or []: pending.extend(arm.children)
            pending.extend((node.attrs.get("fields") or {}).values())
        return cost

    def wrapper(self, callee, mode, fallible, error):
        """The spawn of section 5.1: test the scope flag, call; tracked keeps a mut flag set after a failure."""
        fail_fast = mode not in {"plain", "signalled"}
        tracked = mode.startswith("tracked")
        checked = mode in {"checked", "tracked_checked", "signalled_checked"}
        signalled = mode.startswith("signalled")
        token = callee.token
        name = lambda text: Node("name", token, text)
        literal = lambda value: Node("literal", token, value)
        result = callee.attrs["return"]
        value_type = result.elem if fallible else result
        params = [Node("param", p.token, p.value, attrs=dict(p.attrs)) for p in callee.attrs["params"]]
        arguments = [Node("prefix", token, "mut" if p.attrs["mutable"] else "move", [name(p.value)])
                     if p.attrs["mutable"] or (_owned(p.attrs["type"]) and not is_ref_fn_param(p) and not p.attrs.get("readonly"))
                     else name(p.value) for p in params]
        call = Node("call", token, children=[name(callee.value), *arguments])
        if fallible: call = Node("prefix", token, "try", [call])
        body = []
        if fail_fast:
            params.insert(0, Node("param", token, FLAG, attrs={"type": BOOL, "mutable": tracked, "comptime": False}))
            if checked:
                body.append(Node("if", token, children=[name(FLAG)], attrs={"else": [], "body": [
                    self.failure(token, error, CANCELLED)]}))
            if fallible and tracked: body.append(Node("assign", token, "=", [name(FLAG), literal(True)]))
        if signalled:  # a void task reports success as true, so its handle is probed like a bool
            body += [Node("expr", token, children=[call])]
            done = Node("return", token, children=[literal(True)])
            value_type = BOOL
        elif value_type.name == "void":
            body += [Node("expr", token, children=[call])]
            done = Node("return", token)
        else:
            body.append(Node("bind", token, _VALUE, [call], {"mutable": False, "type": None}))
            done = Node("return", token, children=[_result(token, value_type)])
        if tracked and fallible: body.append(Node("assign", token, "=", [name(FLAG), literal(False)]))
        body.append(done)
        return Node("fn", token, f"__task_spawn_{mode}_{callee.value}", body,
                    {"params": params, "return": Ty("error", value_type, error), "using": None, "constraints": []})


def rewrite(program, *, lowered=False):
    """Rewrite the forms of program in place.

    A lowered program holds none but the calls of work.submit and work.finish, which are
    ordinary functions: a call of task or time names a function by now, and the checker knows
    no spawn or task_scope. Those two calls are looked for again, because the first pass does
    not read the blocks inside a closure.

    Returns the faults of the task.join calls it left for the checker to refuse."""
    if lowered and not any(n.kind == "fn" and ("submit" in n.value or "finish" in n.value) for n in program.children): return ()
    rewriter = _Rewriter(program)
    if not lowered or rewriter.team_operations: rewriter.run()
    return rewriter.refused_joins
