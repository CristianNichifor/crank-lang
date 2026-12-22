"""Erased receiver ABI checks catch cross-wiring even for equal slot signatures."""
from pathlib import Path
import unittest

from crank_lang.frontend.frontend import Ty, compile_source
from crank_lang.ir.ir import lower
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import concrete_calls, verification
from tools.checks.conformance import checked


SOURCE = """
trait Pair {
    fn first(self: ref Self) -> i32
    fn other(self: ref Self) -> i32
}
type Left { n: i32 }
type Right { n: i32 }
impl Pair for Left {
    fn first(self: ref Self) -> i32 { return self.n }
    fn other(self: ref Self) -> i32 { return 100 }
}
impl Pair for Right {
    fn first(self: ref Self) -> i32 { return self.n }
    fn other(self: ref Self) -> i32 { return 200 }
}
fn run(v: ref dyn Pair) -> i32 { return Pair.first(v) + Pair.other(v) }
fn main() {
    let a = Left { n: 1 }
    let b = Right { n: 2 }
    print(run(dyn(Pair, ref a)))
    print(run(dyn(Pair, ref b)))
}
"""


class DynDispatchVerifyTests(unittest.TestCase):
    def test_existing_views_and_tables(self):
        for name in ("view", "methods", "return", "mutable", "nested-record", "nested-result", "fallible"):
            with self.subTest(name=name), verification("native"):
                ir = checked(Path(__file__).parent / "pass" / f"dyn-{name}.crk")
                concrete_calls(ir, "after binding")

    def test_wrong_erased_receiver_and_method_identity(self):
        for defect in ("implementation", "concrete", "table", "entry", "mode", "caller", "getter", "loan"):
            with self.subTest(defect=defect), verification("native"):
                _, _, checker, diagnostics = compile_source(SOURCE)
                self.assertEqual(diagnostics, [])
                ir = lower(checker)
                maker = "dyn$Pair$make$Left"
                fields = ir.functions[maker].children[0].children[0].attrs["fields"]
                call = ir.functions[maker + "$entry0"].children[0].children[0]
                if defect == "implementation":
                    call.attrs["callee"] = call.children[0].value = "Pair__Left__other"
                elif defect == "concrete":
                    fields["env"].attrs["dyn_receiver"] = Ty("Right")
                elif defect == "table":
                    fields["table"].attrs["dyn_table"] = "dyn$Pair$make$Right"
                elif defect == "entry":
                    slots = fields["table"].children[1].attrs["fields"]
                    slots["code0"].value = "dyn$Pair$make$Right$entry0"
                elif defect == "mode":
                    call.children[1].children[0].attrs["dyn_mut_receiver"] = True
                elif defect == "caller":
                    ir.functions["dyn$Pair$call0"].children[0].children[0].value = "code1"
                elif defect == "getter":
                    ir.functions["dyn$Pair$call0"].children[1].children[0].children[1].value = "table"
                else:
                    fields["env"].children[1].children[0].attrs["binding"] = -1
                with self.assertRaisesRegex(IRInvariantError, "dynamic dispatch"):
                    concrete_calls(ir, "damaged")

    def test_wrong_single_method_entry(self):
        with verification("native"):
            ir = checked(Path(__file__).parent / "pass" / "dyn-view.crk")
            fn = ir.functions["dyn$Scale$make$Product"]
            fn.children[0].children[0].attrs["fields"]["code"].value = "dyn$Scale$make$Offset$entry"
            with self.assertRaisesRegex(IRInvariantError, "dynamic dispatch"):
                concrete_calls(ir, "damaged")
