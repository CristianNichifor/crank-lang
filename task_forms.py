"""Structured tasks, slice C1 of docs/CONCURRENCY-DESIGN.md (strategy A).

The sequential executor runs a task to completion at its spawn, so a scope
needs no node of its own below the checker: this pass rewrites the three
forms into statements every backend already compiles. A Task(T) handle is an
!T local, an explicit join moves it, and the closing brace tries the
unjoined handles in spawn order. A program that uses none of the forms never
reaches this module.
"""
from frontend import BOOL, Fault, Node, Ty

CANCELLED = "task cancelled"
_FLAG = "__task_cancelled"
_VALUE = "__task_value"
_LOOPS = {"while", "for"}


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


def _try_of(node, kind):
    return node.kind == "prefix" and node.value == "try" and node.children[0].kind == kind


class _Scope:
    def __init__(self, name, fail_fast, flag, outer):
        self.name, self.fail_fast, self.flag, self.outer = name, fail_fast, flag, outer
        self.handles = {}  # handle name -> joined explicitly; insertion order is spawn order

    def owns(self, name):
        """Whether name is a scope or a handle of this block or of one around it."""
        return name == self.name or name in self.handles or (self.outer is not None and self.outer.owns(name))


class _Rewriter:
    def __init__(self, program):
        self.program = program
        self.functions = {n.value: n for n in program.children if n.kind == "fn"}
        self.wrappers = {}
        self.count = 0

    def run(self):
        for declaration in list(self.program.children):
            if declaration.kind in {"fn", "test"} and declaration.children:
                self.statements(declaration.children, None, True)
        self.program.children.extend(self.wrappers.values())

    def statements(self, body, scope, top):
        for index, statement in enumerate(body):
            if statement.kind == "expr" and _try_of(statement.children[0], "task_scope"):
                body[index] = self.scope(statement.children[0].children[0], scope)
                continue
            if statement.kind == "bind" and _try_of(statement.children[0], "spawn"):
                spawn = statement.children[0].children[0]
                if scope is None or not top:
                    self.misplaced_spawn(spawn, scope)
                self.check_scope_name(spawn, scope)
                for argument in spawn.children[0].children[1:]: self.expression(argument, scope, top)
                statement.children[0] = self.spawn(spawn, scope)
                scope.handles[statement.value] = False
                continue
            statement.children = [self.expression(child, scope, top) for child in statement.children]
            for inner in _nested(statement): self.statements(inner, scope, False)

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

    def expression(self, node, scope, top):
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
        self.statements(body, scope, True)
        joins = [Node("expr", token, children=[Node("prefix", token, "try", [Node("prefix", token, "move", [Node("name", token, name)])])])
                 for name, joined in scope.handles.items() if not joined]
        flag = [Node("bind", token, scope.flag, [Node("literal", token, False)], {"mutable": True, "type": None})] if scope.fail_fast else []
        return Node("if", token, children=[Node("literal", token, True)], attrs={"body": [*flag, *body, *joins], "else": []})

    def check_exits(self, body, in_loop):
        for statement in body:
            if statement.kind == "return" or (statement.kind in {"break", "continue"} and not in_loop):
                raise Fault("E307", f"{statement.kind} cannot leave a task_scope block", statement.token,
                            "Assign to an outer mut binding and leave after the scope.")
            for inner in _nested(statement): self.check_exits(inner, in_loop or statement.kind in _LOOPS)

    def spawn(self, spawn, scope):
        call = spawn.children[0]
        callee = self.functions.get(call.children[0].value) if call.kind == "call" and call.children[0].kind == "name" else None
        if callee is None:
            raise Fault("E301", "spawn takes a direct call to a named function", call.token)
        if any(p.attrs["comptime"] for p in callee.attrs["params"]):
            raise Fault("E309", "This slice spawns only functions without comptime parameters", call.token)
        if callee.attrs.get("using"):
            raise Fault("E302", f"{callee.value} declares using {callee.attrs['using']}: a task does not inherit with bindings",
                        call.token, "Pass the capability as an explicit argument.")
        fallible = callee.attrs["return"].name == "error"
        if fallible and not scope.fail_fast: return call
        key = (callee.value, scope.fail_fast)
        if key not in self.wrappers: self.wrappers[key] = self.wrapper(callee, scope.fail_fast, fallible)
        token = call.token
        flag = [Node("prefix", token, "mut", [Node("name", token, scope.flag)])] if scope.fail_fast else []
        return Node("call", token, children=[Node("name", token, self.wrappers[key].value), *flag, *call.children[1:]])

    def wrapper(self, callee, fail_fast, fallible):
        """The spawn of section 5.1: test the scope flag, call, keep the flag set after a failure."""
        token = callee.token
        name = lambda text: Node("name", token, text)
        literal = lambda value: Node("literal", token, value)
        result = callee.attrs["return"]
        value_type = result.elem if fallible else result
        params = [Node("param", p.token, p.value, attrs=dict(p.attrs)) for p in callee.attrs["params"]]
        arguments = [Node("prefix", token, "mut", [name(p.value)]) if p.attrs["mutable"] else name(p.value) for p in params]
        call = Node("call", token, children=[name(callee.value), *arguments])
        if fallible: call = Node("prefix", token, "try", [call])
        body = []
        if fail_fast:
            params.insert(0, Node("param", token, _FLAG, attrs={"type": BOOL, "mutable": True, "comptime": False}))
            body.append(Node("if", token, children=[name(_FLAG)], attrs={"else": [], "body": [
                Node("return", token, children=[Node("call", token, children=[name("fail"), literal(CANCELLED)])])]}))
            if fallible: body.append(Node("assign", token, "=", [name(_FLAG), literal(True)]))
        if value_type.name == "void":
            body += [Node("expr", token, children=[call])]
            done = Node("return", token)
        else:
            body.append(Node("bind", token, _VALUE, [call], {"mutable": False, "type": None}))
            done = Node("return", token, children=[name(_VALUE)])
        if fail_fast and fallible: body.append(Node("assign", token, "=", [name(_FLAG), literal(False)]))
        body.append(done)
        return Node("fn", token, f"__task_spawn_{'fail_fast' if fail_fast else 'join_all'}_{callee.value}", body,
                    {"params": params, "return": Ty("error", value_type), "using": None, "constraints": []})


def rewrite(program):
    _Rewriter(program).run()
