"""Calls of functions without compile-time parameters do not read the callee's parameters again."""
from dataclasses import replace
import unittest

from crank_lang.frontend.frontend import compile_source
from crank_lang.ir.ir import Lowerer


MIXED = '''
    fn add(a:i32, b:i32)->i32 { return a + b }
    fn pick(comptime T:Type, value:T)->T { return value }
    fn main()->i32 { return add(1,2) + add(pick(i32,3),4) + pick(i32,add(5,6)) }
'''


def plain(calls):
    body = " + ".join(f"add({i},{i})" for i in range(calls))
    return f'''
        fn add(a:i32, b:i32)->i32 {{ return a + b }}
        fn main()->i32 {{ return {body} }}
    '''


class Counted(tuple):
    """A parameter tuple that counts how often it is walked."""
    def __new__(cls, items, reads):
        made = super().__new__(cls, items)
        made.reads = reads
        return made

    def __iter__(self):
        self.reads.append(1)
        return super().__iter__()


class PlainCallLoweringTests(unittest.TestCase):
    def lowerer(self, source):
        _, _, checker, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [], [diagnostic.message for diagnostic in diagnostics])
        return Lowerer(checker)

    def test_signature_records_whether_a_parameter_is_compile_time(self):
        signatures = self.lowerer(MIXED).function_signatures
        self.assertIs(signatures["add"].generic, False)
        self.assertIs(signatures["main"].generic, False)
        self.assertIs(signatures["pick"].generic, True)
        for signature in signatures.values():
            self.assertEqual(signature.generic, any(param.comptime for param in signature.params))

    def walks(self, calls):
        lowerer = self.lowerer(plain(calls))
        reads = []
        signature = lowerer.function_signatures["add"]
        lowerer.function_signatures["add"] = replace(signature, params=Counted(signature.params, reads))
        ir = lowerer.lower()
        self.assertEqual(sorted(ir.functions), ["add", "main"])
        self.assertEqual(lowerer.specializations, {("add", ()): "add", ("main", ()): "main"})
        return len(reads)

    def test_parameter_walks_do_not_grow_with_the_number_of_plain_calls(self):
        self.assertEqual(self.walks(1), self.walks(6))

    def test_plain_path_lowers_the_same_ir_as_the_general_path(self):
        fast = self.lowerer(MIXED)
        general = self.lowerer(MIXED)
        # With the flag set, every call takes the path that reads each parameter.
        general.function_signatures = {name: replace(signature, generic=True)
                                       for name, signature in general.function_signatures.items()}
        first, second = fast.lower(), general.lower()
        self.assertEqual(first.dump(), second.dump())
        self.assertEqual(list(first.functions), list(second.functions))
        self.assertEqual(fast.specializations, general.specializations)

    def test_plain_call_keeps_its_arguments_and_callee(self):
        lowerer = self.lowerer(plain(2))
        ir = lowerer.lower()
        pending, calls = [ir.functions["main"]], []
        while pending:
            node = pending.pop()
            if node.kind == "call": calls.append(node)
            pending.extend(node.children)
            pending.extend(node.attrs.get("body", ()))
        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assertEqual(call.children[0].value, "add")
            self.assertEqual(call.attrs["callee"], "add")
            self.assertEqual(len(call.children), 3)


if __name__ == "__main__":
    unittest.main()
