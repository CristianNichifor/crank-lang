"""One typed success boundary must preserve the erased receiver loan."""
from pathlib import Path
import unittest

from crank_lang.frontend.frontend import Fault, compile_source
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import concrete_calls, verification

SOURCE = Path(__file__).parent / "fixtures" / "dyn-typed-loan.crk"
START = SOURCE.read_text().split("    let before")[0]


class TypedLoanTests(unittest.TestCase):
    def reject(self, source, code):
        _, _, checker, diagnostics = compile_source(source + "fn main() {}")
        if diagnostics:
            self.assertEqual(diagnostics[0].code, code, diagnostics)
        else:
            with self.assertRaises(Fault) as failed:
                lower(checker)
            self.assertEqual(failed.exception.diagnostic.code, code)

    def test_typed_successes_cannot_outlive_the_receiver(self):
        for result, method, use in (("ref i32", "current", "n"), ("[]i32", "tail", "n[0]")):
            with self.subTest(method=method):
                call = f"Read.{method}(item, ok)"
                self.reject(START + f"let n = try {call} line.bias = 0 return {use} }}", "E172")
                self.reject(START.replace("ReadError!i32 {", f"ReadError!{result} {{")
                            + f"return {call} }}", "E171")

    def test_typed_loan_does_not_admit_a_second_lender(self):
        for result in ("ref i32", "[]i32"):
            with self.subTest(result=result):
                self.reject(f"""error E {{ Missing }}
trait Read {{ fn get(self: ref Self, data: []i32) -> E!{result} }}
fn check(value: ref dyn Read) {{}}
""", "E228")

    def test_unwrapped_results_retain_the_receiver_in_ir(self):
        for defect in ("before", "n", "fallback", "summary", "adapter"):
            with self.subTest(defect=defect), verification("native"):
                ir = lower(compile_path(SOURCE)[1])
                concrete_calls(ir, "valid")
                if defect == "summary":
                    ir.functions["dyn$Read$call0"].attrs["return_origins"] = [1]
                elif defect == "adapter":
                    ir.functions["dyn$Read$make$Line$entry1"].attrs["return_origins"] = [1]
                elif defect == "fallback":
                    block = ir.functions["__test_2"].children
                    ids = {n.value: n.attrs["binding"] for n in block if n.kind == "bind"}
                    ir.binding_info[ids["fallback"]]["origins"].remove(ids["line"])
                else:
                    binding = next(n for n in ir.functions["run"].children if n.value == defect)
                    ir.binding_info[binding.attrs["binding"]]["origins"].clear()
                with self.assertRaises(IRInvariantError):
                    concrete_calls(ir, "corrupt")
