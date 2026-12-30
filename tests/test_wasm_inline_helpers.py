"""Tiny helpers read computed arguments straight off the operand stack."""
import unittest

from crank_lang.backends.direct_wasm.wasm_code import decode
from crank_lang.backends.direct_wasm.wasm_inline import Function, inline_calls
from crank_lang.backends.shared.wasm_binary import OP, call, const, local_get, local_set

# An external call is observable and may trap, so it is never forwarded as a
# local read or a constant.
BYTE = call(10)
# byte - 48 < 10, the shape of a digit test.
DIGIT = const(48, "i32") + OP["i32.sub"] + const(10, "i32") + OP["i32.lt_u"]
BLOCK = OP["block"] + b"\x7f"


class StackedArgumentTests(unittest.TestCase):
    def expand(self, body, args, *, signature=("i32",), params=(), result="i32", sites=1, **options):
        leaf = Function(signature, result, [], body)
        caller = Function(params, result, [], (args + call(0)) * sites)
        self.assertEqual(inline_calls({0: leaf, 1: caller}, {1}, **options), ({0}, {0}))
        self.assertEqual(caller.decoded, decode(caller.code))
        self.assertEqual(leaf.code, body)
        return caller.code

    def test_computed_argument_read_once_first_needs_no_local(self):
        for suffix in (b"", OP["return"], OP["return"] + OP["unreachable"]):
            with self.subTest(suffix=suffix):
                self.assertEqual(self.expand(local_get(0) + DIGIT + suffix, BYTE), BYTE + DIGIT)

    def test_every_site_of_a_leaf_gets_the_same_expansion(self):
        code = self.expand(local_get(0) + DIGIT, BYTE, sites=3, result=None)
        self.assertEqual(code, (BYTE + DIGIT) * 3)

    def test_forwarded_later_argument_follows_the_stacked_one(self):
        body = local_get(0) + local_get(1) + OP["i32.add"] + const(1, "i32") + OP["i32.add"]
        code = self.expand(body, BYTE + local_get(0), signature=("i32", "i32"), params=("i32",))
        self.assertEqual(code, BYTE + local_get(0) + OP["i32.add"] + const(1, "i32") + OP["i32.add"])

    def test_two_computed_arguments_keep_their_order(self):
        body = local_get(0) + local_get(1) + OP["i32.sub"] + OP["i32.eqz"]
        code = self.expand(body, BYTE + call(11), signature=("i32", "i32"))
        self.assertEqual(code, BYTE + call(11) + OP["i32.sub"] + OP["i32.eqz"])

    def test_hot_loop_leaf_takes_its_argument_from_the_stack(self):
        loop = OP["loop"] + b"\x40"
        leaf = Function(("i32",), None, [], local_get(0) + OP["drop"] + loop + OP["end"])
        caller = Function((), None, [], loop + BYTE + call(0) + OP["end"])
        self.assertEqual(inline_calls({0: leaf, 1: caller}, {1}), ({0}, {0}))
        self.assertEqual(caller.code, loop + BYTE + OP["drop"] + loop + OP["end"] + OP["end"])

    def test_stored_argument_is_kept_where_the_stack_cannot_serve(self):
        # A forwarded argument before a stored one would change the order.
        twice = local_get(0) + local_get(1) + OP["i32.add"] + local_get(1) + OP["i32.add"]
        code = self.expand(twice, local_get(0) + const(5, "i32"), signature=("i32", "i32"), params=("i32",))
        self.assertEqual(code, const(5, "i32") + local_set(2) + local_get(0) + local_get(2) + OP["i32.add"]
                         + local_get(2) + OP["i32.add"])
        # A later read, a write, or a read that is not first keeps the local.
        for body in (local_get(0) + local_get(0) + OP["i32.mul"] + OP["i32.eqz"],
                     local_get(0) + OP["i32.eqz"] + local_set(0) + local_get(0),
                     const(48, "i32") + local_get(0) + OP["i32.sub"] + OP["i32.eqz"]):
            with self.subTest(body=body):
                self.assertEqual(self.expand(body, BYTE), BYTE + local_set(0) + body)

    def test_block_and_debug_expansions_keep_the_parameter_local(self):
        early = (local_get(0) + OP["i32.eqz"] + OP["if"] + b"\x40" + const(7, "i32") + OP["return"] + OP["end"]
                 + const(1, "i32"))
        self.assertTrue(self.expand(early, BYTE).startswith(BYTE + local_set(0) + BLOCK + local_get(0)))
        body = local_get(0) + DIGIT
        self.assertEqual(self.expand(body, BYTE, debug=object()), BYTE + local_set(0) + body)

    def test_cleared_local_and_trapping_tail_keep_the_ordinary_form(self):
        leaf = Function(("i32",), "i32", ["i32"], local_get(0) + local_get(1) + OP["i32.add"] + OP["i32.eqz"])
        caller = Function((), "i32", [], BYTE + call(0))
        self.assertEqual(inline_calls({0: leaf, 1: caller}, {1}), ({0}, {0}))
        self.assertEqual(caller.code, BYTE + local_set(0) + const(0, "i32") + local_set(1) + leaf.code)
        trap = local_get(0) + OP["drop"] + OP["unreachable"]
        self.assertEqual(self.expand(trap, BYTE, result=None), BYTE + local_set(0) + trap)


if __name__ == "__main__":
    unittest.main()
