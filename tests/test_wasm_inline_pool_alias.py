"""An argument that names a pool local is stored, not forwarded.

A caller's pool of expansion locals outlives an inlining round. A leaf expanded
in one round can end in local.get of a pool slot, right before a call that only
becomes a leaf in the next round. Forwarding that read would let the new
expansion overwrite the slot before reading it.
"""
import unittest

from crank_lang.backends.direct_wasm.wasm_code import LOCAL_GET, LOCAL_SET, LOCAL_TEE, decode
from crank_lang.backends.direct_wasm.wasm_inline import Function, inline_calls
from crank_lang.backends.shared.wasm_binary import OP, call, const, local_get, local_set

ADD, MUL = OP["i32.add"], OP["i32.mul"]
A, C, B, CALLER = 0, 1, 2, 3
# C doubles its argument. It has one call site, inside B, so B is a leaf only
# from the second round on.
DOUBLE = local_get(0) + const(2, "i32") + MUL


def run(function, *arguments):
    """Result of straight-line i32 code: locals, small constants, add and mul."""
    values = list(arguments) + [0] * len(function.locals)
    stack = []
    for op, immediate, raw in decode(function.code):
        if op == LOCAL_GET:
            stack.append(values[immediate])
        elif op == LOCAL_SET:
            values[immediate] = stack.pop()
        elif op == LOCAL_TEE:
            values[immediate] = stack[-1]
        elif op == 0x41 and len(raw) == 2 and raw[1] < 64:
            stack.append(raw[1])
        elif raw == ADD:
            stack.append(stack.pop() + stack.pop())
        elif raw == MUL:
            stack.append(stack.pop() * stack.pop())
        else:
            raise AssertionError(f"unexpected instruction {raw.hex()}")
    assert len(stack) == 1, stack
    return stack[0]


class PoolLocalArgumentTests(unittest.TestCase):
    def inline(self, a, b, site):
        """Caller with two sites of `site`, after expanding a, b and C into it."""
        caller = Function(("i32",), "i32", [], site * 2 + ADD)
        functions = {A: a, C: Function(("i32",), "i32", [], DOUBLE), B: b, CALLER: caller}
        expanded, unreferenced = inline_calls(functions, {CALLER})
        self.assertEqual((expanded, unreferenced), ({A, B, C}, {A, B, C}))
        self.assertEqual(caller.decoded, decode(caller.code))
        self.assertNotIn(OP["call"], [raw[:1] for _, _, raw in caller.decoded])
        return caller

    def test_callee_local_does_not_overwrite_the_forwarded_pool_local(self):
        # A returns v + 1 through its local; B returns v + 2v through its own.
        a = Function(("i32",), "i32", ["i32"], local_get(0) + const(1, "i32") + ADD + local_set(1) + local_get(1))
        b = Function(("i32",), "i32", ["i32"],
                     local_get(0) + call(C) + local_set(1) + local_get(0) + local_get(1) + ADD)
        caller = self.inline(a, b, local_get(0) + call(A) + call(B))
        for x in (0, 1, 5):
            with self.subTest(x=x):
                self.assertEqual(run(caller, x), 2 * 3 * (x + 1))
        # The caller's own parameter is no pool local: A still reads it directly.
        self.assertTrue(caller.code.startswith(local_get(0) + const(1, "i32") + ADD))

    def test_cleared_callee_local_does_not_zero_the_argument(self):
        a = Function(("i32",), "i32", ["i32"], local_get(0) + const(1, "i32") + ADD + local_set(1) + local_get(1))
        # Local 1 is read before any write, so the expansion clears its slot.
        b = Function(("i32",), "i32", ["i32"],
                     local_get(0) + call(C) + local_get(1) + ADD + local_get(0) + ADD)
        caller = self.inline(a, b, local_get(0) + call(A) + call(B))
        for x in (0, 1, 5):
            with self.subTest(x=x):
                self.assertEqual(run(caller, x), 2 * 3 * (x + 1))

    def test_stored_earlier_argument_does_not_replace_a_later_pool_local(self):
        # A writes its parameter, so its result is left in the first pool slot,
        # the one B's first parameter is stored into.
        a = Function(("i32",), "i32", [], local_get(0) + const(1, "i32") + ADD + local_set(0) + local_get(0))
        # B(p, q) = 2p + q + p
        b = Function(("i32", "i32"), "i32", [],
                     local_get(0) + call(C) + local_get(1) + ADD + local_get(0) + ADD)
        caller = self.inline(a, b, const(5, "i32") + local_get(0) + call(A) + call(B))
        for x in (0, 1, 7):
            with self.subTest(x=x):
                self.assertEqual(run(caller, x), 2 * (15 + x + 1))


if __name__ == "__main__":
    unittest.main()
