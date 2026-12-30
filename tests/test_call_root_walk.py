"""Call loan checks keep storage roots separate from names used to compute an index."""
from unittest import TestCase
from unittest.mock import patch

from crank_lang.frontend.frontend import Binding, Checker, Node, Ty, compile_source


def name(value):
    return Node("name", None, value)


def pair(left, right):
    return Node("binary", None, "+", [left, right])


class CallRootWalkTests(TestCase):
    def setUp(self):
        self.checker = Checker(Node("program", None))

    def test_one_scope_probe_per_written_name_including_index_operands(self):
        probes = []

        class Scope(dict):
            def get(self, name, default=None):
                probes.append(name)
                return super().get(name, default)

        def borrowing(source):
            return Binding(Ty("slice", Ty("i32")), False, view_sources=frozenset([source]))

        self.checker.scopes = [
            {"viewed": borrowing("outer")},
            Scope(viewed=borrowing("table"), table=borrowing("other"), pos=Binding(Ty("usize"), False)),
        ]
        def element():
            return Node("index", None, children=[name("viewed"), name("pos")])

        expr = element()
        for _ in range(31):
            expr = pair(expr, element())
        self.assertEqual(self.checker.mentioned_roots(expr), {"viewed", "table", "pos"})
        self.assertCountEqual(probes, ["viewed", "pos"])
        probes.clear()
        self.assertEqual(self.checker.shared_roots(expr), {"viewed", "table"})
        self.assertEqual(probes, ["viewed"])

    def test_calls_and_record_initializers(self):
        call = Node("call", None, children=[name("read"), name("arg")])
        record = Node("record", None, "Row", attrs={"fields": {"stored": name("value")}})
        arg = pair(call, record)
        self.assertEqual(self.checker.read_roots(arg), {"arg"})
        self.assertEqual(self.checker.mentioned_roots(arg), {"read", "arg", "value"})
        self.checker.scopes[0]["read"] = Binding(Ty("fn"), False)
        self.assertEqual(self.checker.read_roots(arg), {"read", "arg"})

    def test_nested_expressions_use_one_root_collection(self):
        expr = name("a")
        for _ in range(48):
            expr = pair(expr, name("b"))
        with patch.object(self.checker, "read_roots", wraps=self.checker.read_roots) as walk:
            self.assertEqual(self.checker.shared_roots(expr), {"a", "b"})
            self.assertEqual(walk.call_count, 1)

    def test_diagnostic_order_only_scans_scopes_for_multiple_implicit_roots(self):
        class Scope(dict):
            def __iter__(self):
                raise AssertionError("unnecessary scan of declarations")

        self.checker.scopes = [Scope()]
        expr = pair(name("b"), pair(name("b"), name("a")))
        self.assertEqual(self.checker.report_order(expr, {"a", "b", "c"}), ["b", "a", "c"])
        self.checker.scopes = [{"last": None, "first": None}, {"last": None}]
        self.assertEqual(self.checker.report_order(expr, {"a", "last", "first"}), ["a", "first", "last"])

    def test_earlier_expression_conflicts_with_first_mutable_loan(self):
        source = """
fn use(a: i32, b: mut i32, c: mut i32) {}
fn run(x: mut i32, y: mut i32) {
    use(y + x, mut x, mut y)
}
"""
        errors = compile_source(source)[-1]
        self.assertEqual([(e.code, e.message) for e in errors],
                         [("E112", "Overlapping access to 'x' in call to use")])
