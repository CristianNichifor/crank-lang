"""Structured tasks, slice C1 of docs/CONCURRENCY-DESIGN.md (strategy A).

The sequential executor runs a task to completion at its spawn, so a scope
needs no node of its own below the checker: this pass rewrites the three
forms into statements every backend already compiles. A Task(T) handle is an
!T local, an explicit join moves it, and the closing brace tries the
unjoined handles in spawn order. A program that uses none of the forms never
reaches this module.
"""
from frontend import BOOL, NUMBERS, TASK_CANCEL, TIME_CLOCK, Fault, Node, Ty

CANCELLED = "task cancelled"
DEADLINE = "deadline exceeded"
_FLAG = "__task_cancelled"
_VALUE = "__task_value"
_LOOPS = {"while", "for"}
_PROBED = frozenset(NUMBERS - {"f32", "f64"} | {"bool"})  # a failure is the only way two catch fallbacks differ


def _owned(ty):
    """Whether a parameter of this type takes its argument by value that only moves: not a scalar, view or ref."""
    return ty.name not in _PROBED | {"f32", "f64", "str", "slice", "ref"}


def _nested(statement):
    kind = statement.kind
    if kind == "if": return [statement.attrs["body"], statement.attrs["else"]]
    if kind in {"while", "for", "unsafe", "with"}: return [statement.attrs["body"]]
    if kind == "match": return [arm.children for arm in statement.attrs["arms"]]
    return []


def _operands(expression):
    yield from expression.children
    yield from expression.attrs.get("fields", {}).values()


def _task_member(node, member):
    return (node.kind == "member" and node.value == member and node.children[0].kind == "name"
            and node.children[0].value == "task")


def _task_call(node, member, count):
    return node.kind == "call" and len(node.children) == count + 1 and _task_member(node.children[0], member)


def _time_call(node, member, count):
    callee = node.children[0] if node.kind == "call" else None
    return (callee is not None and len(node.children) == count + 1 and callee.kind == "member" and callee.value == member
            and callee.children[0].kind == "name" and callee.children[0].value == "time")


def _sets_deadline(program):
    """Whether any call in the program is time.cancel_after(scope, clock, ns): only then can a token hold a live deadline."""
    stack = [program]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
            continue
        if not isinstance(node, Node): continue
        if _time_call(node, "cancel_after", 3): return True
        stack.extend(node.children)
        for value in node.attrs.values():
            if isinstance(value, (list, Node)): stack.append(value)
            elif isinstance(value, dict): stack.extend(value.values())
    return False


# A live deadline is (deadline + 2) * 2 + clock; the cap keeps it inside i64
# (2**61 ns is 73 years past the clock's origin).
_LIVE_DEADLINE_CAP = 2 ** 61


def _try_of(node, kind):
    return node.kind == "prefix" and node.value == "try" and node.children[0].kind == kind


def _state(token, value):
    """A task.Cancel constant; only this module converts a u8 to the nominal type."""
    return Node("cast", token, None, [Node("literal", token, value)], {"type": TASK_CANCEL, "task_internal": True})


def _requests(statement):
    """Whether a statement of a scope body calls task.request_cancel, outside nested task_scope blocks."""
    def visit(node):
        if not isinstance(node, Node) or node.kind == "task_scope": return False
        if _task_call(node, "request_cancel", 1): return True
        return any(visit(child) for child in _operands(node)) or any(visit(s) for inner in _nested(node) for s in inner)
    return visit(statement)


class _Scope:
    def __init__(self, name, fail_fast, flag, outer):
        self.name, self.fail_fast, self.flag, self.outer = name, fail_fast, flag, outer
        self.handles = {}  # handle name -> joined explicitly; insertion order is spawn order
        self.fallible = []  # per top-level spawn, in order: whether its callee can fail
        self.spawned = 0
        self.probed_first = False  # the first update binds the flag, so it needs no false initializer
        self.tokens = []  # (name, its bind) of task.cancel_token(this scope) bindings still in scope, refreshed after each flag update
        self.spawn_sites = {}  # handle name -> its spawn token, where the closing-brace join reports
        self.joined_as_value = set()  # handles whose explicit join is used as a value, so a void handle keeps !void
        self.observed = False  # a cancel token reads the flag, so the last spawn updates it too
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

    def owns(self, name):
        """Whether name is a scope or a handle of this block or of one around it."""
        return name == self.name or name in self.handles or (self.outer is not None and self.outer.owns(name))


class _Rewriter:
    def __init__(self, program):
        self.program = program
        self.functions = {n.value: n for n in program.children if n.kind == "fn"}
        self.wrappers = {}
        self.count = 0
        self.helpers = {}
        self.live_deadlines = _sets_deadline(program)  # task.check reads the clock only when some scope can arm a deadline

    def run(self):
        for declaration in list(self.program.children):
            if declaration.kind in {"fn", "test"} and declaration.children:
                self.statements(declaration.children, None, True)
        self.program.children.extend(self.wrappers.values())
        self.program.children.extend(self.helpers.values())

    def statements(self, body, scope, top, shadow=frozenset()):
        after, before = {}, {}
        shadow = set(shadow)
        for index, statement in enumerate(body):
            if scope is not None and not statement.attrs.get("task_follow_up"):
                self.reject_token_writes(statement, scope.live_tokens() - shadow)
            if statement.kind == "expr" and _task_call(statement.children[0], "request_cancel", 1):
                body[index], after[index] = self.request_cancel(statement, scope)
                continue
            if statement.kind == "expr" and _time_call(statement.children[0], "cancel_after", 3):
                body[index], after[index] = self.cancel_after(statement, scope, top)
                continue
            if not top and statement.kind == "bind": shadow.add(statement.value)
            if statement.kind == "bind" and _task_call(statement.children[0], "cancel_token", 1):
                self.cancel_token(statement, scope, top)
                continue
            if top and scope is not None and statement.kind == "bind":  # a later binding of the name ends the token
                scope.tokens = [entry for entry in scope.tokens if entry[0] != statement.value]
            if statement.kind == "expr" and _try_of(statement.children[0], "task_scope"):
                body[index] = self.scope(statement.children[0].children[0], scope)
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
            for inner in _nested(statement): self.statements(inner, scope, False, shadow)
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
        visit(statement)

    def request_cancel(self, statement, scope):
        """task.request_cancel(scope): set the scope flag and refresh its tokens (section 4)."""
        token = statement.token
        named = statement.children[0].children[1]
        if scope is None or named.kind != "name" or not scope.owns(named.value) or named.value in scope.handles:
            raise Fault("E300", "task.request_cancel names a task scope in lexical scope", token)
        if named.value != scope.name:
            raise Fault("E309", f"This slice requests cancellation only of the innermost task scope, {scope.name}", token)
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
        raise Fault("E309", "This slice binds a spawned task with let at the top level of its task_scope block",
                    spawn.token, "Buffer(Task(T)) fan-out arrives with slice C3.")

    def check_scope_name(self, spawn, scope):
        if spawn.value == scope.name: return
        outer = scope.outer
        while outer is not None and outer.name != spawn.value: outer = outer.outer
        if outer is None:
            raise Fault("E300", f"spawn names {spawn.value}, which is not a task scope in lexical scope", spawn.token)
        raise Fault("E309", f"This slice spawns only into the innermost task scope, {scope.name}", spawn.token)

    def cancel_token(self, statement, scope, top):
        named = statement.children[0].children[1]
        target = scope
        while target is not None and not (named.kind == "name" and named.value == target.name): target = target.outer
        if target is None:
            raise Fault("E300", "task.cancel_token names a task scope in lexical scope", statement.token)
        if target is not scope or not top or statement.attrs.get("type") is not None:
            raise Fault("E309", "This slice binds task.cancel_token(scope) with let at the top level of that scope's block",
                        statement.token)
        if statement.attrs.get("mutable"):
            raise Fault("E110", f"Cancel token {statement.value!r} is read-only", statement.token,
                        "Bind it with let; task.request_cancel(scope) is how a scope is cancelled.")
        statement.children[0] = self.token_value(scope, statement.token)
        scope.tokens.append((statement.value, statement))

    def helper(self, name, params, result, body):
        if name not in self.helpers:
            token = self.program.token
            self.helpers[name] = Node("fn", token, name, body(token),
                                      {"params": [Node("param", token, p, attrs={"type": t, "mutable": False, "comptime": False}) for p, t in params],
                                       "return": result, "using": None, "constraints": []})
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

    def check(self, node):
        """task.check(cancel) -> !void: an explicit cancellation point (section 4).

        When the program arms a deadline somewhere, a token can hold one that is
        still running, and the check reads that token's clock against it, so a
        long task notices the deadline passing. Tokens without a deadline (0)
        return before any clock read; programs without time.cancel_after keep
        the plain state test."""
        def body(t):
            raw = lambda: Node("cast", t, None, [Node("name", t, "cancel")], {"type": Ty("i64"), "task_internal": True})
            name = lambda text: Node("name", t, text)
            literal = lambda value: Node("literal", t, value)
            fail = lambda message: Node("return", t, children=[Node("call", t, children=[name("fail"), literal(message)])])
            when = lambda condition, then: Node("if", t, children=[condition], attrs={"else": [], "body": then})
            state = lambda value, message: when(Node("binary", t, "==", [raw(), literal(value)]), [fail(message)])
            if not self.live_deadlines:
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
        helper = "__task_check_live" if self.live_deadlines else "__task_check"
        name = self.helper(helper, [("cancel", TASK_CANCEL)], Ty("error", Ty("void")), body)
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

    def expression(self, node, scope, top):
        if _task_call(node, "never_cancelled", 0): return self.never_cancelled(node.token)
        if node.kind == "call" and node.children[0].kind == "member" and node.children[0].children[0].kind == "name" \
                and node.children[0].children[0].value == "time":
            return self.time_form(node, scope, top)
        if _task_call(node, "cancel_token", 1):
            raise Fault("E309", "This slice binds task.cancel_token(scope) with let at the top level of that scope's block", node.token)
        if _task_call(node, "request_cancel", 1):
            raise Fault("E309", "task.request_cancel(scope) is a statement of a task_scope block", node.token)
        if _task_call(node, "check", 1):
            node.children[1] = self.expression(node.children[1], scope, top)
            return self.check(node)
        if node.kind == "task_scope":
            raise Fault("E306", "The result of a task_scope block is ignored", node.token, "Write try task_scope.")
        if node.kind == "spawn":
            if scope is None: self.misplaced_spawn(node, scope)
            raise Fault("E151", "spawn is error-valued", node.token, "Bind the task with let name = try spawn scope, f(...).")
        if _task_call(node, "join", 1):
            operand = node.children[1]
            handle = operand.children[0] if operand.kind == "prefix" and operand.value == "move" else None
            if scope is None or handle is None or handle.kind != "name" or handle.value not in scope.handles:
                raise Fault("E303", "task.join consumes a handle of the enclosing task scope: task.join(move handle)", node.token)
            if not top:
                raise Fault("E309", "This slice joins a task at the top level of its task_scope block", node.token)
            scope.handles[handle.value] = True
            return operand
        if scope is not None and node.kind == "name" and scope.owns(node.value):
            raise Fault("E303", f"{node.value} cannot leave its task_scope block", node.token,
                        "A scope is named only by spawn; a handle is consumed only by task.join(move handle).")
        node.children = [self.expression(child, scope, top) for child in node.children]
        fields = node.attrs.get("fields")
        if fields:
            for name in fields: fields[name] = self.expression(fields[name], scope, top)
        return node

    def scope(self, node, outer):
        token = node.token
        init = node.children[0]
        if not (_task_call(init, "scope", 2) and _task_call(init.children[1], "sequential", 0)
                and init.children[2].kind == "member" and init.children[2].value in {"fail_fast", "join_all"}
                and _task_member(init.children[2].children[0], "Policy")):
            raise Fault("E309", "A task scope is task.scope(task.sequential(), task.Policy.fail_fast or task.Policy.join_all)",
                        init.token, "The sequential executor is the only executor of slice C1.")
        body = node.attrs["body"]
        self.check_exits(body, False)
        self.count += 1
        scope = _Scope(node.value, init.children[2].value == "fail_fast", f"{_FLAG}_{self.count}", outer)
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
        flag = [Node("bind", token, scope.flag, [Node("literal", token, False)], {"mutable": True, "type": None})] if (scope.updaters() or scope.requests) and not scope.probed_first else []
        return Node("if", token, children=[Node("literal", token, True)], attrs={"body": [*flag, *body, *joins], "else": [], "match_scope": True})

    def clock(self, token, value):
        name = self.helper(f"__time_clock_{value}", [], TIME_CLOCK, lambda t: [Node("return", t, children=[
            Node("cast", t, None, [Node("literal", t, value)], {"type": TIME_CLOCK, "task_internal": True})])])
        return Node("call", token, children=[Node("name", token, name)])

    def now(self, token, clock):
        """time.now(clock) -> i64: monotonic nanoseconds of the host clock; the test clock always reads 0."""
        def body(t):
            raw = Node("cast", t, None, [Node("name", t, "clock")], {"type": Ty("u8"), "task_internal": True})
            host = Node("call", t, children=[Node("name", t, "__time_monotonic_ns")])
            return [Node("if", t, children=[Node("binary", t, "==", [raw, Node("literal", t, 1)])],
                         attrs={"else": [], "body": [Node("return", t, children=[host])]}),
                    Node("return", t, children=[Node("cast", t, None, [Node("literal", t, 0)], {"type": Ty("i64")})])]
        name = self.helper("__time_now", [("clock", TIME_CLOCK)], Ty("i64"), body)
        return Node("call", token, children=[Node("name", token, name), clock])

    def host_type(self, token):
        """The Host record of core.host: the capability type whose fields are stdin, stdout, stderr and files."""
        for declaration in self.program.children:
            if (declaration.kind == "type" and declaration.attrs.get("capability")
                    and {f.value for f in declaration.children} == {"stdin", "stdout", "stderr", "files"}):
                return Ty(declaration.value)
        raise Fault("E309", "time.monotonic(host) needs the Host capability", token,
                    "Declare fn main(host: Host) and pass host to time.monotonic.")

    def host_clock(self, token, host):
        """time.monotonic(host): the host clock is authority, so it descends from the Host token (borrowed)."""
        host_type = Ty("ref", self.host_type(token))
        name = self.helper("__time_monotonic", [("host", host_type)], TIME_CLOCK, lambda t: [Node("return", t, children=[
            Node("cast", t, None, [Node("literal", t, 1)], {"type": TIME_CLOCK, "task_internal": True})])])
        if not (host.kind == "prefix" and host.value == "ref"): host = Node("prefix", host.token, "ref", [host])
        return Node("call", token, children=[Node("name", token, name), host])

    def time_form(self, node, scope, top):
        token = node.token
        if _time_call(node, "monotonic", 0):
            raise Fault("E309", "time.monotonic takes the Host capability: time.monotonic(host)", token,
                        "Declare fn main(host: Host) and pass host; time.test_clock() needs no capability.")
        if _time_call(node, "monotonic", 1): return self.host_clock(token, self.expression(node.children[1], scope, top))
        if _time_call(node, "test_clock", 0): return self.clock(token, 0)
        if _time_call(node, "now", 1): return self.now(token, self.expression(node.children[1], scope, top))
        if _time_call(node, "cancel_after", 3):
            raise Fault("E309", "time.cancel_after(scope, clock, ns) is a statement at the top level of that scope's block", token)
        raise Fault("E309", f"time.{node.children[0].value} is not a function of this slice", token,
                    "The time functions are time.monotonic(host), time.test_clock, time.now and time.cancel_after.")

    def cancel_after(self, statement, scope, top):
        """time.cancel_after(scope, clock, ns): later spawns and token reads see "deadline exceeded" once now >= start + ns."""
        token = statement.token
        call = statement.children[0]
        named = call.children[1]
        if scope is None or named.kind != "name" or not scope.owns(named.value) or named.value in scope.handles:
            raise Fault("E300", "time.cancel_after names a task scope in lexical scope", token)
        if named.value != scope.name or not top:
            raise Fault("E309", "time.cancel_after(scope, clock, ns) is a statement at the top level of that scope's block", token)
        if scope.deadline is not None:
            raise Fault("E309", "This slice sets one deadline per task scope", token)
        self.count += 1
        names = (f"__task_clock_{self.count}", f"__task_deadline_{self.count}", f"__task_expired_{self.count}", f"__task_live_{self.count}")
        clock = self.expression(call.children[2], scope, top)
        span = self.expression(call.children[3], scope, top)
        bind = lambda name, value, mutable=False: Node("bind", token, name, [value], {"mutable": mutable, "type": None, "task_follow_up": True})
        start = Node("binary", token, "+", [self.now(token, Node("name", token, names[0])), span])
        first = bind(names[0], clock)
        live = self.live_deadline(token, Node("name", token, names[0]), Node("name", token, names[1]))
        follow = [bind(names[1], start), bind(names[3], live), bind(names[2], self.expired(scope, token, names), True)]
        scope.deadline = names
        for name, token_bind in scope.tokens:
            token_bind.attrs["mutable"] = True
            follow.append(Node("assign", token, "=", [Node("name", token, name), self.token_value(scope, token)], {"task_follow_up": True}))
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
        return update

    def deadline_gate(self, target, scope):
        """Wrap a spawn's call so an expired deadline fails it with "deadline exceeded" without running it."""
        token = target.token
        callee_name = target.children[0].value
        inner = next((w for w in self.wrappers.values() if w.value == callee_name), None) or self.functions[callee_name]
        key = ("deadline", callee_name)
        if key not in self.wrappers:
            name = lambda text: Node("name", token, text)
            params = [Node("param", p.token, p.value, attrs=dict(p.attrs)) for p in inner.attrs["params"]]
            arguments = [Node("prefix", token, "mut" if p.attrs["mutable"] else "move", [name(p.value)])
                         if p.attrs["mutable"] or _owned(p.attrs["type"]) else name(p.value) for p in params]
            result = inner.attrs["return"]
            value_type = result.elem if result.name == "error" else result
            call = Node("call", token, children=[name(inner.value), *arguments])
            if result.name == "error": call = Node("prefix", token, "try", [call])
            body = [Node("if", token, children=[name("__task_expired")], attrs={"else": [], "body": [
                Node("return", token, children=[Node("call", token, children=[name("fail"), Node("literal", token, DEADLINE)])])]})]
            if value_type.name == "void":
                body += [Node("expr", token, children=[call]), Node("return", token)]
            else:
                body += [Node("bind", token, _VALUE, [call], {"mutable": False, "type": None}), Node("return", token, children=[name(_VALUE)])]
            params.insert(0, Node("param", token, "__task_expired", attrs={"type": BOOL, "mutable": False, "comptime": False}))
            self.wrappers[key] = Node("fn", token, f"__task_spawn_deadline_{inner.value}", body,
                                      {"params": params, "return": Ty("error", value_type), "using": None, "constraints": []})
        return Node("call", token, children=[Node("name", token, self.wrappers[key].value), Node("name", token, scope.deadline[2]), *target.children[1:]])

    def check_exits(self, body, in_loop):
        for statement in body:
            if statement.kind == "return" or (statement.kind in {"break", "continue"} and not in_loop):
                raise Fault("E307", f"{statement.kind} cannot leave a task_scope block", statement.token,
                            "Assign to an outer mut binding and leave after the scope.")
            for inner in _nested(statement): self.check_exits(inner, in_loop or statement.kind in _LOOPS)

    def spawn_fallible(self, spawn):
        call = spawn.children[0]
        callee = self.functions.get(call.children[0].value) if call.kind == "call" and call.children[0].kind == "name" else None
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
        for statement in body:
            expression = statement.children[0] if statement.kind == "expr" and statement.children else None
            if expression is not None and expression.kind == "prefix" and expression.value == "try" and _task_call(expression.children[0], "join", 1):
                continue
            visit(statement)
        return used

    def spawn(self, spawn, scope, handle=None):
        """The call a spawn becomes, and the catch sentinels that probe its handle afterwards, if any.

        Only a later spawn reads the flag, so a spawn with no fallible spawn
        before it skips the test and the last spawn skips the update. An integer
        or bool handle is probed in place, so the flag stays a plain local;
        another handle type passes the flag by mut to a tracking wrapper."""
        call = spawn.children[0]
        callee = self.functions.get(call.children[0].value) if call.kind == "call" and call.children[0].kind == "name" else None
        if callee is None:
            raise Fault("E301", "spawn takes a direct call to a named function", call.token)
        if any(p.attrs["comptime"] for p in callee.attrs["params"]):
            raise Fault("E309", "This slice spawns only functions without comptime parameters", call.token)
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
        if mode == "plain" and fallible: target = call
        else:
            key = (callee.value, mode)
            if key not in self.wrappers: self.wrappers[key] = self.wrapper(callee, mode, fallible)
            flag = []
            if mode.startswith("tracked"): flag = [Node("prefix", token, "mut", [Node("name", token, scope.flag)])]
            elif mode in {"checked", "signalled_checked"}: flag = [Node("name", token, scope.flag)]
            target = Node("call", token, children=[Node("name", token, self.wrappers[key].value), *flag, *call.children[1:]])
        if not probed: return target, None
        return target, (False, True) if value_type.name == "bool" or signalled else (0, 1)

    def wrapper(self, callee, mode, fallible):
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
                     if p.attrs["mutable"] or _owned(p.attrs["type"]) else name(p.value) for p in params]
        call = Node("call", token, children=[name(callee.value), *arguments])
        if fallible: call = Node("prefix", token, "try", [call])
        body = []
        if fail_fast:
            params.insert(0, Node("param", token, _FLAG, attrs={"type": BOOL, "mutable": tracked, "comptime": False}))
            if checked:
                body.append(Node("if", token, children=[name(_FLAG)], attrs={"else": [], "body": [
                    Node("return", token, children=[Node("call", token, children=[name("fail"), literal(CANCELLED)])])]}))
            if fallible and tracked: body.append(Node("assign", token, "=", [name(_FLAG), literal(True)]))
        if signalled:  # a void task reports success as true, so its handle is probed like a bool
            body += [Node("expr", token, children=[call])]
            done = Node("return", token, children=[literal(True)])
            value_type = BOOL
        elif value_type.name == "void":
            body += [Node("expr", token, children=[call])]
            done = Node("return", token)
        else:
            body.append(Node("bind", token, _VALUE, [call], {"mutable": False, "type": None}))
            done = Node("return", token, children=[name(_VALUE)])
        if tracked and fallible: body.append(Node("assign", token, "=", [name(_FLAG), literal(False)]))
        body.append(done)
        return Node("fn", token, f"__task_spawn_{mode}_{callee.value}", body,
                    {"params": params, "return": Ty("error", value_type), "using": None, "constraints": []})


def rewrite(program):
    _Rewriter(program).run()
