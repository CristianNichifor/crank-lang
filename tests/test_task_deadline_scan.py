"""task_forms asks whether the program arms a deadline only for the first task.check (a297).

task.check(cancel) reads the clock only in a program that calls time.cancel_after somewhere.
The pass used to scan the whole program for that call before every rewrite, the second
rewrite of a build (the lowered program, which has no task.check left) included. These
tests pin the answer the scan gives, that the lazy answer equals a scan of the program as
written wherever the two calls stand, how many scans a rewrite makes and the diagnostics of
a misplaced time.cancel_after.
"""
from copy import deepcopy
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crank_lang.frontend import task_forms  # noqa: E402
from crank_lang.frontend.frontend import Fault, Node, Parser, Ty  # noqa: E402

HEAD = "fn plain(n: i64) -> i64 { return n + 1 }\n"
OPEN = "    try task_scope tasks = task.scope(task.sequential(), task.Policy.join_all) {\n"
ARM = "time.cancel_after(tasks, clock, time.from_nanos(5))"


def function(name, *lines, scope=False):
    indent = "        " if scope else "    "
    body = "".join(f"{indent}{line}\n" for line in lines)
    if scope: body = f"{OPEN}{body}    }}\n"
    return f"fn {name}(clock: time.Clock, cancel: task.Cancel) -> task.Error!i64 {{\n{body}    return 0\n}}\n"


CHECK = function("checks", "try task.check(cancel)")
ARMS = function("arms", ARM, "let a = try spawn tasks, plain(1)", scope=True)
SPAWNS = function("spawns", "let a = try spawn tasks, plain(1)", scope=True)
# name -> (source, whether the program arms a deadline, scans one rewrite makes)
PROGRAMS = {
    "no check, no deadline": (HEAD + SPAWNS, False, 0),
    "no check, a deadline": (HEAD + ARMS, True, 0),
    "check alone": (HEAD + CHECK, False, 1),
    "two checks, no deadline": (HEAD + CHECK + function("again", "try task.check(cancel)", "try task.check(cancel)"), False, 1),
    "check in a function before the deadline": (HEAD + CHECK + ARMS, True, 1),
    "check in a function after the deadline": (HEAD + ARMS + CHECK, True, 0),
    "check in the scope before its deadline": (
        HEAD + function("both", "try task.check(cancel)", ARM, "let a = try spawn tasks, plain(1)", scope=True), True, 1),
    "check in the scope after its deadline": (
        HEAD + function("both", ARM, "try task.check(cancel)", "let a = try spawn tasks, plain(1)", scope=True), True, 0),
    "check in a test before the deadline": (
        HEAD + 'test "checks" { try task.check(task.never_cancelled()) }\n' + ARMS, True, 1),
    "only time forms": (HEAD + function("clocks", "let at = time.now(clock)", "let span = time.from_millis(2)"), False, 0),
}
REJECTED = {
    "as a value": function("f", f"let done = {ARM}", scope=True),
    "nested": function("f", f"if true {{ {ARM} }}", scope=True),
    "outside a scope": function("f", ARM),
    "twice": function("f", ARM, ARM, scope=True),
    "of a handle": function("f", "let a = try spawn tasks, plain(1)", "time.cancel_after(a, clock, time.from_nanos(5))", scope=True),
    "after a check": function("f", "try task.check(cancel)", f"let done = {ARM}", scope=True),
}
# (code, message, line, column) of the one diagnostic each rejected source reports.
EXPECTED_FAULTS = {
    "as a value": ("E309", "time.cancel_after(scope, clock, span) is a statement at the top level of that scope's block", 4, 37),
    "nested": ("E309", "time.cancel_after(scope, clock, span) is a statement at the top level of that scope's block", 4, 19),
    "outside a scope": ("E300", "time.cancel_after names a task scope in lexical scope", 3, 5),
    "twice": ("E309", "This slice sets one deadline per task scope", 5, 9),
    "of a handle": ("E300", "time.cancel_after names a task scope in lexical scope", 5, 9),
    "after a check": ("E309", "time.cancel_after(scope, clock, span) is a statement at the top level of that scope's block", 5, 37),
}


def rewritten(source):
    """The rewritten program, the answer of a scan of the program as written, and the scans the rewrite made."""
    program = Parser(source).program()
    written = task_forms._sets_deadline(deepcopy(program))
    original, scans = task_forms._sets_deadline, [0]
    def counted(tree):
        scans[0] += 1
        return original(tree)
    task_forms._sets_deadline = counted
    try: task_forms.rewrite(program)
    finally: task_forms._sets_deadline = original
    return program, written, scans[0]


def check_helpers(program):
    return sorted(node.value for node in program.children if node.attrs.get("compiler_helper") and node.value.startswith("__task_check"))


def call(namespace, member, *arguments, token=None):
    return Node("call", token, children=[Node("member", token, member, [Node("name", token, namespace)]), *arguments])


class Scan(unittest.TestCase):
    """_sets_deadline: time.cancel_after with three arguments, wherever a node can hold another."""

    def setUp(self):
        self.token = Parser("fn f() {}\n").program().token
        self.arm = call("time", "cancel_after", *(Node("name", self.token, name) for name in "abc"), token=self.token)

    def holder(self, **attrs):
        return Node("program", self.token, children=[Node("fn", self.token, "f", [], attrs)])

    def test_the_call_is_found_in_children_and_in_attribute_containers(self):
        token, arm = self.token, self.arm
        places = {
            "child": Node("program", token, children=[Node("expr", token, children=[arm])]),
            "operand of another call": Node("program", token, children=[call("time", "now", arm, token=token)]),
            "node attribute": self.holder(init=arm),
            "list attribute": self.holder(body=[Node("expr", token, children=[arm])]),
            "nested list attribute": self.holder(arms=[[Node("literal", token, 1)], [arm]]),
            "dict attribute": self.holder(fields={"left": Node("literal", token, 1), "right": arm}),
            "list in a dict attribute": self.holder(fields={"items": [arm]}),
            "after leaf attributes": self.holder(type=Ty("i64"), mutable=False, label=None, count=3, name="x", body=[arm]),
        }
        for name, program in places.items():
            with self.subTest(name): self.assertIs(task_forms._sets_deadline(program), True)

    def test_other_shapes_and_unfollowed_values_are_no_deadline(self):
        token, names = self.token, [Node("name", self.token, name) for name in "abcd"]
        others = {
            "two arguments": call("time", "cancel_after", *names[:2], token=token),
            "four arguments": call("time", "cancel_after", *names, token=token),
            "another namespace": call("task", "cancel_after", *names[:3], token=token),
            "another member": call("time", "sleep", *names[:3], token=token),
            "a plain name": Node("call", token, children=[Node("name", token, "cancel_after"), *names[:3]]),
            "a member of a member": Node("call", token, children=[
                Node("member", token, "cancel_after", [Node("member", token, "time", [Node("name", token, "time")])]), *names[:3]]),
            "the member unapplied": Node("member", token, "cancel_after", [Node("name", token, "time")]),
        }
        for name, node in others.items():
            with self.subTest(name): self.assertIs(task_forms._sets_deadline(Node("program", token, children=[node])), False)
        # A tuple and a dict inside a dict were never followed: they hold facts, not syntax.
        self.assertIs(task_forms._sets_deadline(self.holder(spawn=(self.arm, 1))), False)
        self.assertIs(task_forms._sets_deadline(self.holder(table={"inner": {"deep": self.arm}})), False)
        self.assertIs(task_forms._sets_deadline(self.holder(type=Ty("i64"), mutable=True, label=None, count=0, name="")), False)

    def test_containers_of_a_subclass_are_still_followed(self):
        class Items(list): pass
        class Table(dict): pass
        self.assertIs(task_forms._sets_deadline(self.holder(body=Items([self.arm]))), True)
        self.assertIs(task_forms._sets_deadline(self.holder(fields=Table(a=self.arm))), True)
        self.assertIs(task_forms._sets_deadline(Items([self.holder(), self.holder(init=self.arm)])), True)


class LazyAnswer(unittest.TestCase):
    def test_the_check_helper_follows_the_program_as_written(self):
        for name, (source, arms, _) in PROGRAMS.items():
            with self.subTest(name):
                program, written, _ = rewritten(source)
                self.assertIs(written, arms)
                if "task.check" in source:
                    self.assertEqual(check_helpers(program), ["__task_check_live" if arms else "__task_check"])
                else:
                    self.assertEqual(check_helpers(program), [])

    def test_the_live_check_reads_the_clock_and_the_plain_one_does_not(self):
        def clock_reads(source):
            program, _, _ = rewritten(source)
            helper = next(node for node in program.children if node.value in {"__task_check", "__task_check_live"})
            pending, found = [helper], 0
            while pending:
                node = pending.pop()
                if isinstance(node, list): pending.extend(node)
                elif isinstance(node, Node):
                    found += node.kind == "name" and node.value == "__time_monotonic_ns"
                    pending.extend([node.children, *node.attrs.values()])
            return found
        self.assertEqual(clock_reads(PROGRAMS["check alone"][0]), 0)
        self.assertEqual(clock_reads(PROGRAMS["check in a function before the deadline"][0]), 1)
        self.assertEqual(clock_reads(PROGRAMS["check in a function after the deadline"][0]), 1)

    def test_every_check_of_a_program_calls_the_same_helper(self):
        source = HEAD + CHECK + ARMS + function("again", "try task.check(cancel)", "try task.check(cancel)")
        program, _, scans = rewritten(source)
        self.assertEqual(check_helpers(program), ["__task_check_live"])
        self.assertEqual(scans, 1)

    def test_a_rewritten_program_has_nothing_left_to_ask(self):
        """The second rewrite of a build sees the rewritten program again: no task.check, so no scan."""
        for name in ("check alone", "check in a function before the deadline", "check in the scope after its deadline"):
            with self.subTest(name):
                program, _, _ = rewritten(PROGRAMS[name][0])
                before = [node.value for node in program.children]
                original, scans = task_forms._sets_deadline, [0]
                def counted(tree):
                    scans[0] += 1
                    return original(tree)
                task_forms._sets_deadline = counted
                try: task_forms.rewrite(program)
                finally: task_forms._sets_deadline = original
                self.assertEqual(scans[0], 0)
                self.assertEqual([node.value for node in program.children], before)

    def test_interface_facts_read_costs_without_an_answer(self):
        program = Parser(PROGRAMS["check in a function before the deadline"][0]).program()
        tasks = task_forms._Rewriter(program)
        self.assertIsNone(tasks.live_deadlines)
        self.assertGreater(tasks.static_cost(tasks.functions["plain"]), 0)
        self.assertIsNone(tasks.live_deadlines)


class Work(unittest.TestCase):
    def test_scans_per_rewrite(self):
        for name, (source, _, expected) in PROGRAMS.items():
            with self.subTest(name): self.assertEqual(rewritten(source)[2], expected)

    def test_scans_do_not_grow_with_the_program(self):
        filler = "".join(function(f"filler_{i}", "try task.check(cancel)") for i in range(30))
        self.assertEqual(rewritten(HEAD + filler)[2], 1)
        self.assertEqual(rewritten(HEAD + ARMS + filler)[2], 0)


class Diagnostics(unittest.TestCase):
    def test_a_misplaced_deadline_keeps_its_diagnostic(self):
        self.assertEqual(set(EXPECTED_FAULTS), set(REJECTED))
        for name, body in REJECTED.items():
            with self.subTest(name), self.assertRaises(Fault) as raised:
                rewritten(HEAD + body)
            found = raised.exception.diagnostic
            self.assertEqual((found.code, found.message, found.token.line, found.token.col), EXPECTED_FAULTS[name], name)


if __name__ == "__main__":
    unittest.main()
