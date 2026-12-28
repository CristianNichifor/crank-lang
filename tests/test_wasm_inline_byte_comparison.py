"""Loop-hot byte comparisons keep their helper and lose just the wrapper."""
import unittest

from crank_lang.backends.direct_wasm.wasm_code import CALL, decode
from crank_lang.backends.direct_wasm.wasm_inline import Function, inline_calls
from crank_lang.backends.shared.wasm_binary import OP, call, const, local_get

HELPER = 88
ARGS = local_get(0) + local_get(1) + local_get(2)
TYPES = ("i32", "i32", "i64")
# The length test must keep the helper conditional after expansion.
BODY = (local_get(2) + const(12, "i64") + OP["i64.eq"] + OP["if"] + b"\x7f"
        + ARGS + call(HELPER) + OP["else"] + const(0, "i32") + OP["end"])


def calls(function):
    return [immediate for op, immediate, _ in decode(function.code) if op == CALL]


def loop(code):
    return OP["loop"] + b"\x40" + code + OP["end"]


def use(index):
    return ARGS + call(index) + OP["drop"]


class InlineByteComparison(unittest.TestCase):
    def test_hot_and_cold_sites_in_one_caller(self):
        wrapper = Function(TYPES, "i32", [], BODY)
        caller = Function(TYPES, None, [], loop(use(0)) + use(0))
        result = inline_calls({0: wrapper, 1: caller}, {1}, bytes_equal=HELPER)
        self.assertEqual(result, ({0}, set()))
        self.assertEqual(caller.code, loop(BODY + OP["drop"]) + use(0))

    def test_repeated_caller_and_direct_loop_both_expand(self):
        wrapper = Function(TYPES, "i32", [], BODY)
        entered = Function(TYPES, None, [], use(0))
        caller = Function(TYPES, None, [], loop(ARGS + call(1) + use(0)))
        result = inline_calls({0: wrapper, 1: entered, 2: caller}, {1, 2}, bytes_equal=HELPER)
        self.assertEqual(result, ({0}, {0}))
        self.assertEqual(entered.code, BODY + OP["drop"])
        self.assertEqual(calls(caller), [1, HELPER])

    def test_other_calls_loops_and_large_wrappers_stay_out_of_line(self):
        for body, locals_, count, options in (
            (BODY, [], 2, {}), (BODY, [], 2, {"bytes_equal": 89}),
            (BODY + OP["nop"] * 256, [], 2, {"bytes_equal": HELPER}),
            (BODY, ["i32"] * 33, 2, {"bytes_equal": HELPER}),
            (BODY, [], 5, {"bytes_equal": HELPER}),
            (loop(b"") + BODY, [], 2, {"bytes_equal": HELPER}),
            (BODY + OP["drop"] + BODY, [], 2, {"bytes_equal": HELPER}),
            (BODY, [], 2, {"bytes_equal": HELPER, "compact": {0}}),
        ):
            with self.subTest(body=body, count=count, options=options):
                wrapper = Function(TYPES, "i32", locals_, body)
                caller = Function(TYPES, None, [], loop(use(0) * count))
                result = inline_calls({0: wrapper, 1: caller}, {1}, **options)
                self.assertEqual(result, (set(), set()))
                self.assertEqual(calls(caller), [0] * count)

    def test_module_budget_applies_across_different_wrappers(self):
        functions = {index: Function(TYPES, "i32", [], BODY) for index in range(5)}
        functions[5] = Function(TYPES, None, [], loop(b"".join(use(index) * 2 for index in range(5))))
        inline_calls(functions, {5}, bytes_equal=HELPER)
        self.assertEqual(calls(functions[5]), [HELPER] * 8 + [4, 4])
