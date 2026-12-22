"""Shared method results retain the concrete receiver behind the descriptor."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import concrete_calls, verification

SOURCE = Path(__file__).parent / "pass" / "dyn-loan.crk"
START = SOURCE.read_text().split("    let before")[0]


class DynLoanTests(unittest.TestCase):
    def reject(self, text, code):
        with TemporaryDirectory() as work:
            path = Path(work) / "invalid.crk"
            path.write_text(text)
            _, checker, diagnostics, _ = compile_path(path)
            if diagnostics:
                self.assertEqual(diagnostics[0].code, code, diagnostics)
            else:
                with self.assertRaises(Fault) as failed:
                    lower(checker)
                self.assertEqual(failed.exception.diagnostic.code, code)

    def test_receivers_remain_pinned(self):
        for result, method, use in (("ref i32", "current", "n"), ("[]i32", "tail", "n[0]")):
            with self.subTest(method=method):
                self.reject(START + f"let n = Read.{method}(item) line.bias = 0 return {use} }} fn main() {{}}", "E172")
                self.reject(START.replace("run() -> i32", f"run() -> {result}")
                            + f"return Read.{method}(item) }} fn main() {{}}", "E171")

    def test_helpers_cannot_hide_a_lender(self):
        for result, method, use in (("ref i32", "current", "n"), ("[]i32", "tail", "n[0]")):
            with self.subTest(method=method):
                helper = f"fn lend(x: ref dyn Read) -> {result} {{ return Read.{method}(x) }}"
                self.reject(START + f"let n = lend(item) line.bias = 0 return {use} }}" + helper + "fn main() {}", "E172")
                self.reject(START.replace("run() -> i32", f"run() -> {result}")
                            + "return lend(item) }" + helper + "fn main() {}", "E171")

    def test_no_other_lender_or_writable_view(self):
        for signature in ("ref Self, other: []i32) -> []i32", "mut Self) -> ref i32"):
            mode = "mut" if signature.startswith("mut") else "ref"
            with self.subTest(signature=signature):
                self.reject(f"""trait Read {{ fn get(self: {signature} }}
fn check(value: {mode} dyn Read) {{}}
fn main() {{}}
""", "E228")

    def test_invalid_erased_returns(self):
        for defect in ("before", "n", "origin", "address", "adapter", "other", "role"):
            with self.subTest(defect=defect), verification("native"):
                ir = lower(compile_path(SOURCE)[1])
                concrete_calls(ir, "valid")
                caller = ir.functions["dyn$Read$call0"]
                adapter = ir.functions["dyn$Read$make$Line$entry0"]
                if defect in {"before", "n"}:
                    binding = next(n for n in ir.functions["run"].children if n.value == defect)
                    ir.binding_info[binding.attrs["binding"]]["origins"].clear()
                elif defect == "origin":
                    caller.attrs["return_origins"] = []
                elif defect == "address":
                    caller.children[1].children[0].children[1].children[0].attrs["binding"] = -1
                elif defect == "other":
                    adapter.attrs["return_origins"] = [1]
                elif defect == "adapter":
                    adapter.attrs.pop("dyn_loan")
                else:
                    caller.attrs.pop("dyn_loan")
                with self.assertRaises(IRInvariantError):
                    concrete_calls(ir, "corrupt")
