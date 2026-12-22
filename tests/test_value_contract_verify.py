"""Reused IR must still connect values with correctly typed consumers."""
import unittest

from crank_lang.frontend.frontend import Ty, compile_source
from crank_lang.ir.ir import lower
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import nodes, structural, verification

SOURCE = """
type Point { n: i32 }
fn f(x: i32, b: bool) -> i32 {
    let a = [2]i32 { x, 3 }
    let p = Point { n: a[0] }
    mut y = 0
    if b { y = p.n + 1 }
    return y
}
fn main() { print(f(2, true)) }
"""


class ValueContractTests(unittest.TestCase):
    def program(self):
        _, _, checker, diagnostics = compile_source(SOURCE)
        self.assertEqual(diagnostics, [])
        return lower(checker)

    def test_bad_operands_in_reused_ir(self):
        for kind, change, reason in (
            ("bind", lambda n, b: n.children.__setitem__(0, b), "bind operand"),
            ("assign", lambda n, b: n.children.__setitem__(1, b), "assign operand"),
            ("array", lambda n, b: n.children.pop(), "array initializer"),
            ("array", lambda n, b: n.children.__setitem__(0, b), "array operand"),
            ("record", lambda n, b: n.attrs["fields"].update(n=b), "record operand"),
            ("member", lambda n, b: setattr(n, "value", "missing"), "member has no declared field"),
            ("index", lambda n, b: n.children.__setitem__(1, b), "noninteger index"),
            ("binary", lambda n, b: n.children.__setitem__(1, b), "binary operand"),
            ("return", lambda n, b: n.children.clear(), "return operand"),
            ("return", lambda n, b: n.children.__setitem__(0, b), "return operand"),
        ):
            with self.subTest(kind=kind, reason=reason), verification("native"):
                ir = self.program()
                body = list(nodes(ir.functions["f"].children))
                boolean = next(n for n in body if n.kind == "name" and n.value == "b")
                bad = next(n for n in body if n.kind == kind)
                change(bad, boolean)
                with self.assertRaises(IRInvariantError) as caught:
                    structural(ir, "replay")
                self.assertIn(f"replay [native], function f: {reason}", caught.exception.diagnostic.message)
                self.assertIs(caught.exception.node, bad)

    def test_condition_and_operator_result(self):
        with verification("direct-wasm"):
            ir = self.program()
            body = list(nodes(ir.functions["f"].children))
            branch = next(n for n in body if n.kind == "if")
            expression = next(n for n in body if n.kind == "binary")
            branch.children[0] = expression
            with self.assertRaisesRegex(IRInvariantError, "if operand"):
                structural(ir, "condition")
            expression.attrs["resolved"] = Ty("bool")
            with self.assertRaisesRegex(IRInvariantError, "binary result"):
                structural(ir, "result")

    def test_variant_and_cast_are_checked_before_use(self):
        source = """
enum Choice { None, Some(i64) }
fn choose(x: i32) -> Choice { return Choice.Some(x as i64) }
fn main() { let value = choose(1) }
"""
        with verification("native"):
            _, _, checker, diagnostics = compile_source(source)
            self.assertEqual(diagnostics, [])
            ir = lower(checker)
            body = list(nodes(ir.functions["choose"].children))
            cast = next(n for n in body if n.kind == "cast")
            variant = next(n for n in body if n.kind == "variant")
            cast.attrs["type"] = Ty("bool")
            with self.assertRaisesRegex(IRInvariantError, "cast result"):
                structural(ir, "cast")
            variant.attrs["tag"] = 1
            with self.assertRaisesRegex(IRInvariantError, "variant payload"):
                structural(ir, "tag")
