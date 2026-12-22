"""Reordering an existing binding can violate scope without changing its type."""
import unittest

from crank_lang.frontend.frontend import compile_source
from crank_lang.ir.ir import lower
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import structural, verification


class BindingScopeTests(unittest.TestCase):
    def test_same_typed_use_requires_a_visible_definition(self):
        source = """
fn f(x: i32, b: bool) -> i32 {
    let a = x + 1
    let y = a + 1
    if b { let local = x + 3 return local }
    return y
}
fn main() { print(f(2, true)) }
"""
        for defect in ("before", "after"):
            with self.subTest(defect=defect), verification("native"):
                _, _, checker, diagnostics = compile_source(source)
                self.assertEqual(diagnostics, [])
                ir = lower(checker)
                body = ir.functions["f"].children
                if defect == "before":
                    body[0], body[1] = body[1], body[0]
                else:
                    body[-1].children[0] = body[2].attrs["body"][-1].children[0]
                with self.assertRaisesRegex(IRInvariantError, "lexical scope"):
                    structural(ir, "reused IR")
