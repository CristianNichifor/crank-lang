"""task_forms.rewrite picks the form of an expression by its kind (a296).

The pass tests a call for each task.member(count) form in one fixed order. These tests pin the
diagnostic each misplaced form reports, what the accepted forms become, and that an expression
which is no task form costs no _task_call probe.
"""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crank_lang.frontend import task_forms  # noqa: E402
from crank_lang.frontend.frontend import Fault, Parser  # noqa: E402

HEAD = "fn double(n: i32) -> i32 { return 2 * n }\nfn consume(n: i32) {}\n"
SCOPE = "    try task_scope tasks = task.scope(task.sequential(), task.Policy.fail_fast) {\n"


def in_scope(*lines):
    body = "".join(f"        {line}\n" for line in lines)
    return f"{HEAD}fn total() -> task.Error!i32 {{\n{SCOPE}{body}    }}\n    return 0\n}}\n"


def plain(*lines):
    body = "".join(f"    {line}\n" for line in lines)
    return f"{HEAD}fn total() -> task.Error!i32 {{\n{body}    return 0\n}}\n"


REJECTED_SOURCES = {
    "parallel without host": plain("let executor = task.parallel()"),
    "cancel token as operand": in_scope("consume(task.cancel_token(tasks))"),
    "cancel token outside its scope": plain("let cancel = task.cancel_token(tasks)"),
    "request cancel as value": in_scope("let done = task.request_cancel(tasks)"),
    "request cancel as operand": in_scope("consume(task.request_cancel(tasks))"),
    "scope result ignored": plain("task_scope tasks = task.scope(task.sequential(), task.Policy.fail_fast) {}"),
    "spawn without try": in_scope("let a = spawn tasks, double(2)"),
    "spawn without scope": plain("let a = spawn tasks, double(2)"),
    "spawn as operand outside scope": plain("consume(spawn tasks, double(2))"),
    "nested spawn": in_scope("if true { let a = try spawn tasks, double(2) }"),
    "join outside scope": plain("let n = try task.join(move a)"),
    "join without move": in_scope("let a = try spawn tasks, double(2)", "let n = try task.join(a)"),
    "join of another name": in_scope("let a = try spawn tasks, double(2)", "let n = try task.join(move tasks)"),
    "nested join": in_scope("let a = try spawn tasks, double(2)", "if true { let n = try task.join(move a) }"),
    "scope leaves": in_scope("consume(tasks)"),
    "handle leaves": in_scope("let a = try spawn tasks, double(2)", "consume(a)"),
    "handle leaves before a later join": in_scope("let a = try spawn tasks, double(2)", "consume(a + try task.join(move a))"),
    "request cancel before leak": in_scope("consume(task.request_cancel(tasks) + tasks)"),
    "leak before request cancel": in_scope("consume(tasks + task.request_cancel(tasks))"),
    "bad policy": plain("try task_scope tasks = task.scope(task.sequential(), task.Policy.other) {}"),
    "bad scope arity": plain("try task_scope tasks = task.scope(task.sequential()) {}"),
    "bad time member": plain("let x = time.unknown()"),
}
ACCEPTED_SOURCES = {
    "joins": in_scope("let a = try spawn tasks, double(2)", "let b = try spawn tasks, double(3)",
                      "consume(try task.join(move a) + try task.join(move b))"),
    "conditional join": in_scope("let a = try spawn tasks, double(2)", "consume(double(1) catch try task.join(move a))"),
    "token and check": in_scope("let cancel = task.cancel_token(tasks)", "try task.check(cancel)",
                                "try task.check(task.never_cancelled())", "task.request_cancel(tasks)"),
    "clock": plain("let clock = time.test_clock()", "let at = time.now(clock)"),
    "unknown members stay calls": plain("let a = task.other()", "let b = task.join(1, 2)", "let c = task.check()",
                                        "let d = other.join(move a)", "let e = task.parallel(1, 2)"),
    "record fields": plain("let pair = Pair { left: task.never_cancelled(), right: double(1) }"),
}
# (code, message, line, column) of the one diagnostic each rejected source reports.
EXPECTED_FAULTS = {'parallel without host': ('E309', 'task.parallel takes the Host capability: task.parallel(host)', 4, 33),
 'cancel token as operand': ('E309', "This slice binds task.cancel_token(scope) with let at the top level of that scope's block", 5, 34),
 'cancel token outside its scope': ('E300', 'task.cancel_token names a task scope in lexical scope', 4, 9),
 'request cancel as value': ('E309', 'task.request_cancel(scope) is a statement of a task_scope block', 5, 39),
 'request cancel as operand': ('E309', 'task.request_cancel(scope) is a statement of a task_scope block', 5, 36),
 'scope result ignored': ('E306', 'The result of a task_scope block is ignored', 4, 5),
 'spawn without try': ('E151', 'spawn is error-valued', 5, 17),
 'spawn without scope': ('E300', 'spawn requires an enclosing task_scope block', 4, 13),
 'spawn as operand outside scope': ('E300', 'spawn requires an enclosing task_scope block', 4, 13),
 'nested spawn': ('E309', 'This slice binds a spawned task with let at the top level of its task_scope block', 5, 31),
 'join outside scope': ('E303', 'task.join consumes a handle of the enclosing task scope: task.join(move handle)', 4, 26),
 'join without move': ('E303', 'task.join consumes a handle of the enclosing task scope: task.join(move handle)', 6, 30),
 'join of another name': ('E303', 'task.join consumes a handle of the enclosing task scope: task.join(move handle)', 6, 30),
 'nested join': ('E309', 'This slice joins a task at the top level of its task_scope block', 6, 40),
 'scope leaves': ('E303', 'tasks cannot leave its task_scope block', 5, 17),
 'handle leaves': ('E303', 'a cannot leave its task_scope block', 6, 17),
 'handle leaves before a later join': ('E303', 'a cannot leave its task_scope block', 6, 17),
 'request cancel before leak': ('E309', 'task.request_cancel(scope) is a statement of a task_scope block', 5, 36),
 'leak before request cancel': ('E303', 'tasks cannot leave its task_scope block', 5, 17),
 'bad policy': ('E309', 'A task scope is task.scope(executor, task.Policy.fail_fast or task.Policy.join_all)', 4, 38),
 'bad scope arity': ('E309', 'A task scope is task.scope(executor, task.Policy.fail_fast or task.Policy.join_all)', 4, 38),
 'bad time member': ('E309', 'time.unknown is not a function of this slice', 4, 25)}


def rewritten(source, module=task_forms):
    program = Parser(source).program()
    module.rewrite(program)
    return program


def walk(node):
    pending = [node]
    while pending:
        item = pending.pop()
        if isinstance(item, (list, tuple)): pending.extend(item)
        elif isinstance(item, dict): pending.extend(item.values())
        elif hasattr(item, "kind") and hasattr(item, "children"):
            yield item
            pending.append(item.children)
            pending.append(item.attrs)


def task_calls(program):
    return sorted(node.children[0].value for node in walk(program)
                  if node.kind == "call" and task_forms._task_member(node.children[0], node.children[0].value))


class RejectedForms(unittest.TestCase):
    def test_each_misplaced_form_keeps_its_diagnostic(self):
        self.assertEqual(set(EXPECTED_FAULTS), set(REJECTED_SOURCES))
        for name, source in REJECTED_SOURCES.items():
            with self.subTest(name), self.assertRaises(Fault) as raised:
                rewritten(source)
            found = raised.exception.diagnostic
            self.assertEqual((found.code, found.message, found.token.line, found.token.col), EXPECTED_FAULTS[name], name)


class AcceptedForms(unittest.TestCase):
    def test_joins_are_numbered_moves_and_no_form_remains(self):
        program = rewritten(ACCEPTED_SOURCES["joins"])
        kinds = {node.kind for node in walk(program)}
        self.assertFalse(kinds & {"task_scope", "spawn"})
        self.assertEqual(task_calls(program), [])
        joins = sorted(node.attrs["task_join"] for node in walk(program) if "task_join" in node.attrs)
        self.assertEqual(joins, [1, 2])
        spawns = sorted(node.attrs["task_spawn"] for node in walk(program) if "task_spawn" in node.attrs)
        self.assertEqual(spawns, [("a", 1), ("b", 2)])

    def test_a_join_that_may_not_run_is_not_numbered(self):
        program = rewritten(ACCEPTED_SOURCES["conditional join"])
        self.assertEqual([node.attrs["task_join"] for node in walk(program) if "task_join" in node.attrs], [])
        self.assertEqual(task_calls(program), [])

    def test_helpers_are_added_in_first_use_order(self):
        program = rewritten(ACCEPTED_SOURCES["token and check"])
        self.assertEqual([node.value for node in program.children if node.attrs.get("compiler_helper")],
                         ["__task_cancel_state", "__task_check", "__task_never_cancelled"])
        program = rewritten(ACCEPTED_SOURCES["clock"])
        self.assertEqual([node.value for node in program.children if node.attrs.get("compiler_helper")],
                         ["__time_clock_0", "__time_now", "__time_instant_now"])

    def test_a_call_that_is_no_form_stays_a_call(self):
        program = rewritten(ACCEPTED_SOURCES["unknown members stay calls"])
        self.assertEqual(task_calls(program), ["check", "join", "other", "parallel"])
        self.assertEqual([node.value for node in program.children if node.attrs.get("compiler_helper")], [])

    def test_record_fields_are_rewritten(self):
        program = rewritten(ACCEPTED_SOURCES["record fields"])
        self.assertEqual(task_calls(program), [])
        self.assertEqual([node.value for node in program.children if node.attrs.get("compiler_helper")], ["__task_never_cancelled"])

    def test_every_node_gets_its_own_child_list(self):
        program = rewritten(ACCEPTED_SOURCES["joins"])
        lists = [id(node.children) for node in walk(program)]
        self.assertEqual(len(lists), len(set(lists)))


class Work(unittest.TestCase):
    def probes(self, terms):
        """_task_call probes of one statement outside any scope whose expression has this many operands."""
        source = plain(f"consume({' + '.join(f'double({i}) * {i}' for i in range(terms))})")
        program = Parser(source).program()
        original, count = task_forms._task_call, [0]
        def counted(node, member, arity):
            count[0] += 1
            return original(node, member, arity)
        task_forms._task_call = counted
        try: task_forms.rewrite(program)
        finally: task_forms._task_call = original
        return count[0]

    def test_operands_that_are_no_form_cost_no_task_call_probe(self):
        self.assertEqual(self.probes(40), self.probes(4))


if __name__ == "__main__":
    unittest.main()
