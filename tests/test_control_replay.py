"""Regression cases for range back edges and the mapping of arms to statements."""
from copy import deepcopy
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import compile_source
from crank_lang.ir import enum_lowering, loop_verify, pass_verify
from crank_lang.ir.ir import lower
from crank_lang.ir.ir_verify import IRInvariantError


def checked(source):
    _, _, checker, diagnostics = compile_source(source)
    if diagnostics:
        raise AssertionError(diagnostics)
    return lower(checker)


class ControlReplayTests(unittest.TestCase):
    def test_limit_and_latch(self):
        for change in ("scope", "latch", "bypass", "write", "call", "removed"):
            with self.subTest(change=change), pass_verify.verification("native"):
                fn = checked("""
                    fn f(n: u32) -> u32 {
                        mut total: u32 = 0
                        for i in 1..n {
                            if i == 4 { continue }
                            total += i
                        }
                        return total
                    }
                """).functions["f"]
                scope = fn.children[1]
                loop = scope.attrs["body"][-1]
                latch, step = loop.attrs["body"]
                limit = loop.children[0].children[1]
                if change == "scope":
                    scope.children[0].value = False
                elif change == "latch":
                    latch.attrs["label"] = "other"
                elif change == "bypass":
                    del latch.attrs["latched"]
                    del step.attrs["range_step"]
                elif change == "write":
                    write = deepcopy(latch.attrs["body"][-1])
                    write.children[0] = deepcopy(limit)
                    latch.attrs["body"].append(write)
                elif change == "call":
                    limit.children = [deepcopy(limit)]
                    limit.kind = "call"
                else:
                    loop.attrs["body"].pop()
                with self.assertRaisesRegex(IRInvariantError, "range induction"):
                    loop_verify.ranges(fn, "test")

    def test_match_arm_body_and_field_order(self):
        source = """
            enum E { Pair { a: i32, b: i32 }, Other }
            fn f(e: E) -> i32 {
                match borrow e {
                    E.Pair { a: x, b: y } { return x - y }
                    _ { return 7 }
                }
            }
        """
        original = enum_lowering.lower_matches

        def transform(ir, checker):
            original(ir, checker)
            branch = ir.functions["f"].children[0].attrs["body"][1]
            body, fallback = branch.attrs["body"], branch.attrs["else"]
            if change == "swap":
                body[-1], fallback[-1] = fallback[-1], body[-1]
            elif change == "field":
                body[1].children[0].value = "b"
            elif change == "binding":
                body[1].value = "y"
            elif change == "duplicate":
                fallback.append(fallback[0])
            elif change == "delete":
                fallback.clear()

        with pass_verify.verification("direct-wasm"), patch.object(enum_lowering, "lower_matches", transform):
            change = None
            checked(source)
            for change in ("field", "swap", "binding", "duplicate", "delete"):
                with self.subTest(change=change), self.assertRaisesRegex(IRInvariantError, "enum match lowering"):
                    checked(source)
