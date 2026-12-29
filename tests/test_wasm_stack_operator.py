"""Small operator leaves can consume the arguments already on the stack."""
import unittest

from crank_lang.backends.direct_wasm.wasm_code import decode
from crank_lang.backends.direct_wasm.wasm_inline import Function, inline_calls
from crank_lang.backends.shared.wasm_binary import OP, call, local_get, local_set


PAIR = local_get(0) + local_get(1)
# Distinct external calls have observable order and may trap. Neither
# producer can be replaced by a simple local.get or constant.
ARGS = call(10) + call(11)


class StackOperatorTests(unittest.TestCase):
    def expand(self, body, *, signature=("i32", "i32"), result="i32", args=ARGS, **options):
        leaf = Function(signature, result, [], body)
        caller = Function((), result, [], args + call(0))
        self.assertEqual(inline_calls({0: leaf, 1: caller}, {1}, **options), ({0}, {0}))
        self.assertEqual(caller.decoded, decode(caller.code))
        self.assertEqual(leaf.code, body)
        return caller

    def test_computed_arguments_stay_ordered_before_trapping_division(self):
        for suffix in (b"", OP["return"], OP["return"] + OP["unreachable"]):
            with self.subTest(suffix=suffix):
                caller = self.expand(PAIR + OP["i32.div_s"] + suffix)
                self.assertEqual(caller.code, ARGS + OP["i32.div_s"])
                self.assertEqual(caller.locals, [])
                self.assertLess(len(caller.code), len(ARGS + call(0)))

    def test_non_integer_values_and_select_keep_stack_order(self):
        cmp = self.expand(PAIR + OP["f64.lt"], signature=("f64", "f64"))
        self.assertEqual(cmp.code, ARGS + OP["f64.lt"])
        select = self.expand(PAIR + local_get(2) + OP["select"], signature=("i64", "i64", "i32"),
                             result="i64", args=ARGS + call(12))
        self.assertEqual(select.code, ARGS + call(12) + OP["select"])
        self.assertEqual(select.locals, [])

    def test_reordered_repeated_and_trapping_tails_keep_normal_expansion(self):
        moves = ARGS + local_set(1) + local_set(0)
        for body in (local_get(1) + local_get(0) + OP["i32.sub"], local_get(0) * 2 + OP["i32.sub"],
                     PAIR + OP["i32.add"] + OP["unreachable"]):
            with self.subTest(body=body):
                self.assertEqual(self.expand(body).code, moves + body)

    def test_debug_keeps_parameter_locations(self):
        body = PAIR + OP["i32.add"]
        caller = self.expand(body, debug=object())
        self.assertEqual(caller.locals, ["i32", "i32"])
        self.assertEqual(caller.code, ARGS + local_set(1) + local_set(0) + body)

    def test_multi_site_limits_and_compact_policy_still_apply(self):
        body = PAIR + OP["i32.mul"]
        original = (ARGS + call(0)) * 2 + OP["i32.add"]
        for options in ({"compact": {0}}, {"limit": len(body) - 1}, {"limit": len(body)}):
            with self.subTest(options=options):
                leaf = Function(("i32", "i32"), "i32", [], body)
                caller = Function((), "i32", [], original)
                expanded, removed = inline_calls({0: leaf, 1: caller}, {1}, **options)
                if options.get("limit") == len(body):
                    self.assertEqual((expanded, removed), ({0}, {0}))
                    self.assertEqual(caller.code, (ARGS + OP["i32.mul"]) * 2 + OP["i32.add"])
                else:
                    self.assertEqual((expanded, removed), (set(), set()))
                    self.assertEqual(caller.code, original)
