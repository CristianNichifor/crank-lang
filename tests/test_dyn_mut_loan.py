"""Read-only slots suspend an exclusive receiver through the result's last use."""
from pathlib import Path
import unittest

from crank_lang.frontend.frontend import Fault, compile_source
from crank_lang.ir.ir import lower
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import concrete_calls, verification

SOURCE = (Path(__file__).parent / "fixtures" / "dyn-mut-loan.crk").read_text()
PRELUDE = SOURCE.split("fn run")[0]
LOCAL = SOURCE.split("    let before")[0]


class ExclusiveLoanTests(unittest.TestCase):
    def reject(self, source, code="E172"):
        _, _, checker, diagnostics = compile_source(source)
        if diagnostics:
            self.assertEqual(diagnostics[0].code, code)
        else:
            with self.assertRaises(Fault) as failed:
                lower(checker)
            self.assertEqual(failed.exception.diagnostic.code, code)

    def test_suspended_receiver(self):
        for write in ("Read.bump(mut item)", "line.bias = 2", "write(mut item)"):
            for loan, use in (("current", "n"), ("tail", "n[0]")):
                with self.subTest(write=write, loan=loan):
                    self.reject(LOCAL + f"let n = Read.{loan}(item) {write} return {use} }}"
                                + "fn write(x: mut dyn Read) { Read.bump(mut x) } fn main() {}")

    def test_parent_and_deferred_use(self):
        self.reject(SOURCE.replace("let total = n[0]", "Read.bump(mut parent) let total = n[0]"))
        self.reject(LOCAL + """let n = Read.current(item)
            defer see(n)
            Read.bump(mut item)
            return 0
        }
        fn see(n: i32) {}
        fn main() {}
        """)

    def test_no_escape_or_mutable_slots(self):
        self.reject("""error Missing { None = "missing" }
            trait Read { fn bad(self: ref Self) -> Missing!ref i32 }
            fn use(x: mut dyn Read) {}
            fn main() {}""", "E228")
        for method, result in (("current", "ref i32"), ("tail", "[]i32")):
            with self.subTest(method=method):
                self.reject(PRELUDE + f"fn escape(x: mut dyn Read) -> {result} {{ return Read.{method}(x) }}"
                            + "fn main() {}", "E171")
        self.reject("""trait Read { fn bad(self: mut Self) -> ref i32 }
            fn use(x: mut dyn Read) {}
            fn main() {}""", "E228")

    def test_replay_receiver_identity_and_write_mode(self):
        for corruption in ("lender", "write"):
            with self.subTest(corruption=corruption), verification("native"):
                _, _, checker, diagnostics = compile_source(SOURCE)
                self.assertEqual(diagnostics, [])
                ir = lower(checker)
                if corruption == "lender":
                    _, holder, result = ir.functions["run"].children[:3]
                    ir.binding_info[result.attrs["binding"]]["origins"].remove(holder.attrs["binding"])
                else:
                    ir.functions["mutdyn$Read$call0"].attrs["params"][0].attrs.pop("dyn_write")
                with self.assertRaises(IRInvariantError):
                    concrete_calls(ir, "corruption")
