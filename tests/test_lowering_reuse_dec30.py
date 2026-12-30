"""Call lowering preserves argument order and the origin of supplied types."""
from dataclasses import replace
import unittest

from crank_lang.frontend.frontend import compile_source
from crank_lang.ir.ir import Lowerer, _lower_owned_fresh
from crank_lang.ir.pass_verify import nodes


SOURCE = """
fn pick(comptime T: Type, comptime U: Type, comptime N: usize, first: T, second: U) -> T {
    return first
}
fn outer(comptime T: Type, comptime U: Type, first: T, second: U) -> T {
    let a = pick(T, U, 2, first, second)
    return pick(T, i32, 2, a, 17)
}
fn call(f: fn(i32) -> i32) -> i32 { return f(7) }
fn main() -> i32 { return outer(i32, i32, 4, 8) }
"""


def calls(fn):
    return [n for n in nodes([fn]) if n.kind == "call"]


class CallArgumentTests(unittest.TestCase):
    def checked(self, source=SOURCE):
        _, _, checker, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [])
        return checker

    def test_same_instance_can_have_different_forwarding_evidence(self):
        ir = Lowerer(self.checked()).lower()
        self.assertEqual(ir.dump(), _lower_owned_fresh(self.checked()).dump())
        entry, = calls(ir.functions["main"])
        forwarded, mixed = calls(ir.functions[entry.attrs["callee"]])
        self.assertEqual(forwarded.attrs["callee"], mixed.attrs["callee"])
        self.assertIs(forwarded.attrs.get("forwards_types"), True)
        self.assertNotIn("forwards_types", mixed.attrs)
        for call, expected in ((entry, [4, 8]), (forwarded, ["first", "second"]), (mixed, ["a", 17])):
            name, args = ir.call_parts(call)
            self.assertEqual(call.attrs["callee"], name)
            self.assertEqual([a.value for a in args], expected)

    def test_indirect_call_keeps_ir_name(self):
        ir = Lowerer(self.checked()).lower()
        call, = calls(ir.functions["call"])
        self.assertEqual(call.attrs["callee"], "fn value f")
        self.assertEqual(call.attrs["callee"], ir.call_parts(call)[0])

    def test_repeated_forwarding_splits_arguments_in_one_pass(self):
        def walks(extra):
            reads = []

            class Parameters(tuple):
                def __iter__(self):
                    reads.append(1)
                    return super().__iter__()

            source = SOURCE.replace("return pick", extra + "return pick")
            lowerer = Lowerer(self.checked(source))
            sig = lowerer.function_signatures["pick"]
            lowerer.function_signatures["pick"] = replace(sig, params=Parameters(sig.params))
            lowerer.lower()
            return len(reads)

        # Each additional call needs the argument split and specialization identity.
        self.assertLessEqual(walks("let b = pick(T, U, 2, a, second) ") - walks(""), 2)
