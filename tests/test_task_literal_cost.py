"""Small literal range scheduling before task rewriting and type lowering."""
import unittest

from crank_lang.frontend import task_forms
from crank_lang.frontend.frontend import Parser, _TASK_FORMS_PARSED
from crank_lang.semantics.interface_facts import TaskFacts


def leaf(bounds="0..4", body="n += i", *, param="x: usize"):
    return f"fn sum({param}) -> usize {{ mut n = x for i in {bounds} {{ {body} }} return n }}"


def cost(source):
    tasks = task_forms._Rewriter(Parser(source).program())
    return tasks.static_cost(tasks.functions["sum"])


class LiteralTaskCostTests(unittest.TestCase):
    def test_only_the_loop_body_scales_with_the_trip_count(self):
        self.assertEqual(cost(leaf("7..=10")), cost(leaf("0..4")))
        step = cost(leaf("0..2")) - cost(leaf("0..1"))
        self.assertGreater(step, 0)
        self.assertEqual(cost(leaf("3..=18")) - cost(leaf("0..1")), 15 * step)
        self.assertLess(cost(leaf("0..16")), task_forms.submit_cost(8))
        for bounds in ("3..=19", "0..x", "0..4 as usize", "4..4", "5..=2", "0..4294967295"):
            with self.subTest(bounds=bounds):
                self.assertEqual(cost(leaf(bounds)), task_forms.UNBOUNDED_COST)

    def test_other_control_flow_calls_and_loans_keep_their_pool_estimate(self):
        for source in (
            leaf(body="for j in 0..2 { n += i + j }"),
            leaf(body="if i == 1 { continue } n += i"),
            leaf(body="n += sum(i)"),
            leaf(body="let same = left == right"),
            leaf(body="n += f(i)", param="x: usize, f: ref fn(usize) -> usize"),
            leaf(param="x: mut usize"),
            leaf().replace("return n", "return other(n)"),
            leaf().replace("for i in 0..4 { n += i }", "while n < 4 { n += 1 }"),
        ):
            with self.subTest(source=source):
                self.assertEqual(cost(source), task_forms.UNBOUNDED_COST)

    def test_batch_pricing_and_imported_cost_agree(self):
        source = leaf("0..16", "n /= 3 n %= 7")
        estimate = cost(source)
        self.assertGreaterEqual(estimate, task_forms.submit_cost(8))
        self.assertLess(estimate, task_forms.submit_cost(2))
        program = Parser(source).program()
        self.assertEqual(TaskFacts(program).of(program.children[0]), {"cost": estimate})
        tasks = task_forms._Rewriter(program)
        call = Parser("sum(7)").expr()
        self.assertTrue(tasks.small(tasks.functions["sum"], call, 2))
        self.assertFalse(tasks.small(tasks.functions["sum"], call, 8))

    def test_literal_spawn_pricing_is_local_to_this_call(self):
        program = Parser(leaf("x..=end", param="x: usize, end: usize"), file="leaf.crk").program()
        tasks = task_forms._Rewriter(program)
        function = tasks.functions["sum"]
        expected = cost(leaf("7..=10", param="x: usize, end: usize"))
        call = Parser("sum(7, 10)", file="leaf.crk").expr()
        self.assertEqual(tasks.spawn_cost(function, call), expected)
        for text, file in (("sum(7, stop)", "leaf.crk"), ("sum(7, 10)", "other.crk"),
                           ("sum(7, 900)", "leaf.crk"), ("sum(7, 10 as usize)", "leaf.crk")):
            with self.subTest(text=text, file=file):
                self.assertEqual(tasks.spawn_cost(function, Parser(text, file=file).expr()), task_forms.UNBOUNDED_COST)
        self.assertEqual(TaskFacts(program).of(function), {"cost": task_forms.TASK_SUBMIT_COST})
        self.assertEqual(tasks.spawn_cost(function, call), expected)

    def test_local_bindings_and_indirect_work_are_not_spawn_arguments(self):
        plain = leaf("0..x")
        for source in (plain.replace("for i", "let x = 2000 for i"),
                       plain.replace("for i", "x = 2000 for i"),
                       leaf("0..n"), leaf("0..x", param="x: mut usize"),
                       leaf("0..x", body="n += other(i)"),
                       leaf("0..x", body="task.request_cancel(tasks)")):
            with self.subTest(source=source):
                tasks = task_forms._Rewriter(Parser(source).program())
                self.assertEqual(tasks.spawn_cost(tasks.functions["sum"], Parser("sum(4)").expr()),
                                 task_forms.UNBOUNDED_COST)

    def test_literal_peer_preserves_a_mixed_worker_group_in_either_order(self):
        self.addCleanup(_TASK_FORMS_PARSED.__setitem__, 0, _TASK_FORMS_PARSED[0])
        compute = "let calc = try spawn tasks, sum(8)"
        read = "let read = try spawn tasks, read_one(mut buf, mut file)"
        for first, second in ((compute, read), (read, compute)):
            with self.subTest(first=first):
                source = leaf("0..x") + f"""
fn read_one(buf: mut []u8, input: mut FileAccess) -> usize {{
    while true {{ return 1 }}
    return 0
}}
fn demo(executor: task.Executor, buf: mut []u8, file: mut FileAccess) -> Error!void {{
    try task_scope tasks = task.scope(executor, task.Policy.join_all) {{
        {first}
        {second}
        print(1)
        let short = try spawn tasks, sum(8)
    }}
}}"""
                tasks = task_forms._Rewriter(Parser(source).program())
                tasks.enum = "TaskError"
                body = tasks.functions["demo"].children[0].children[0].children[0].attrs["body"]
                binds = {n.value: n for n in body if n.kind == "bind"}
                self.assertEqual(tasks.batch_estimate(body, 0), (2, False))
                tasks.run()
                for name in ("calc", "read"):
                    self.assertIn("task_parallel", binds[name].attrs)
                self.assertIn("short", binds["short"].attrs["on_caller"])

    def test_rewrite_keeps_cancellation_before_cost_and_dynamic_peers_on_pool(self):
        self.addCleanup(_TASK_FORMS_PARSED.__setitem__, 0, _TASK_FORMS_PARSED[0])
        source = leaf() + "\n" + leaf("0..x").replace("sum(", "spin(") + """
fn demo(executor: task.Executor, n: usize) -> Error!void {
    try task_scope tasks = task.scope(executor, task.Policy.join_all) {
        let short = try spawn tasks, sum(1)
        let first = try spawn tasks, spin(n)
        let second = try spawn tasks, spin(n + 1)
        task.request_cancel(tasks)
        let stopped = try spawn tasks, spin(4)
    }
}"""
        tasks = task_forms._Rewriter(Parser(source).program())
        tasks.enum = "TaskError"
        scope = tasks.functions["demo"].children[0].children[0].children[0]
        binds = {n.value: n for n in scope.attrs["body"] if n.kind == "bind"}
        tasks.run()
        self.assertIn("short", binds["short"].attrs["on_caller"])
        for name in ("first", "second"):
            self.assertIn("task_parallel", binds[name].attrs)
        self.assertIn("cancel", binds["stopped"].attrs["on_caller"])
        self.assertNotIn("task_parallel", binds["stopped"].attrs)
