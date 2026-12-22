"""Preserve checked handler order and range limits through lowering."""
from copy import deepcopy
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import compile_source
from crank_lang.ir import enum_lowering, loop_verify, pass_verify
from crank_lang.ir.ir import lower
from crank_lang.ir.ir_verify import IRInvariantError


SOURCE = """
enum Mode { First, Last }
error Problem { Empty }
fn read() -> Problem!i32 { fail Problem.Empty }
fn note() -> Problem!void { fail Problem.Empty }
fn recover(p: Problem) -> i32 { return 7 }
fn f(mode: Mode) -> i32 {
    match mode {
        Mode.First {
            note() catch |e| { print(e) print(2) }
            return read() catch |p| recover(p)
        }
        _ { return read() catch |p| { print(p) return 8 } }
    }
}
"""


class CatchOrderTests(unittest.TestCase):
    def checked(self, source):
        _, _, checker, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [])
        return lower(checker)

    def test_handler_branch_and_fallback_order(self):
        original = enum_lowering.lower_matches

        def transform(ir, checker):
            original(ir, checker)
            branch = ir.functions["f"].children[0].attrs["body"][1]
            arm = branch.attrs["body"]
            if change == "swap":
                arm[0], arm[1] = arm[1], arm[0]
            elif change == "source":
                arm[0].children, arm[2].children = arm[2].children, arm[0].children
            elif change == "drop":
                arm.pop()
            elif change == "handler":
                arm[1].attrs["body"].reverse()
            elif change == "tag":
                arm[1].children[0].attrs["tag"] = "value"
            elif change == "fallback":
                error = next(n for n in pass_verify.nodes([arm[-1]]) if n.kind == "enum_take")
                error.children[0].value = "other"
            elif change == "wildcard":
                branch.attrs["else"].reverse()

        with pass_verify.verification("native"), patch.object(enum_lowering, "lower_matches", transform):
            change = None
            self.checked(SOURCE)
            for change in ("swap", "source", "drop", "handler", "tag", "fallback", "wildcard"):
                with self.subTest(change=change), self.assertRaisesRegex(IRInvariantError, "enum match lowering"):
                    self.checked(SOURCE)

    def test_mutable_alias_cannot_invalidate_guard(self):
        with pass_verify.verification("direct-wasm"):
            for index, target in enumerate(("step", "limit")):
                with self.subTest(target=target):
                    fn = self.checked("""
                        fn f(n: u32) -> u32 {
                            mut value: u32 = 1
                            let alias = mut value
                            for i in 0..n { alias += i }
                            return alias
                        }
                    """).functions["f"]
                    loop = next(n for n in pass_verify.nodes(fn.children) if n.kind == "while")
                    alias = fn.children[1]
                    alias.children[0] = deepcopy(loop.children[0].children[index])
                    with self.assertRaisesRegex(IRInvariantError, "range induction"):
                        loop_verify.ranges(fn, "corruption")
