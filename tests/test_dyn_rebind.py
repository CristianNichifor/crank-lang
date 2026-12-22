"""Rebinding a shared descriptor keeps its lender live across every copy."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower
from crank_lang.ir.pass_verify import verification

SOURCE = (Path(__file__).parent / "pass" / "dyn-rebind.crk").read_text()
PRELUDE = SOURCE.split("fn run")[0] + """
trait Add { fn inc(self: mut Self) }
impl Add for Counter { fn inc(self: mut Self) { self.value += 1 } }
fn make(c: ref Counter) -> Slot { return Slot { item: dyn(Read, ref c) } }
fn lend(c: ref Counter) -> ref dyn Read { return dyn(Read, ref c) }
"""


class RebindTests(unittest.TestCase):
    def checked(self, source, library=None):
        with TemporaryDirectory() as work, verification("native"):
            path = Path(work) / "main.crk"
            if library:
                path.with_name("lib.crk").write_text(library)
            path.write_text(source)
            _, checker, diagnostics, _ = compile_path(path)
            if diagnostics:
                error = diagnostics[0]
                raise Fault(error.code, error.message, error.token, error.hint)
            return lower(checker)

    def rejected(self, body, code):
        with self.assertRaises(Fault) as failed:
            self.checked(PRELUDE + "fn main() { mut x = Counter { value: 1 } " + body + " }")
        self.assertEqual(failed.exception.diagnostic.code, code, failed.exception.diagnostic)

    def test_shared_copy_keeps_lender_live(self):
        for source in ("let a: ref dyn Read = dyn(Read, ref x)",
                       "let a: ref dyn Read = lend(x)",
                       "let slot = make(ref x) let a: ref dyn Read = slot.item"):
            for action in ("x.value += 1 check(b, 1)",
                           "defer check(b, 1) x.value += 1",
                           "while true { check(b, 1) x.value += 1 }"):
                with self.subTest(source=source, action=action):
                    self.rejected(source + " let b: ref dyn Read = a " + action, "E172")

    def test_only_shared_typed_names_and_fields(self):
        for body in ("let a: mut dyn Add = dyn(Add, mut x) let b: mut dyn Add = a",
                     "let a: mut dyn Add = dyn(Add, mut x) let b: ref dyn Read = a",
                     "let a: ref dyn Read = dyn(Read, ref x) let b = a",
                     "let a: ref dyn Read = make(ref x).item",
                     "let s = make(ref x) let a = s.item"):
            with self.subTest(body=body):
                self.rejected(body, "E171")

    def test_imported_field_and_parameter(self):
        lib = PRELUDE.replace("trait Read", "pub trait Read").replace("type ", "pub type ")
        lib = lib.replace("fn make", "pub fn make")
        self.checked("""import lib.{Read, Counter, Slot, make}
fn use(slot: ref Slot) -> i32 {
    let a: ref dyn Read = slot.item
    let b: ref dyn Read = a
    return Read.get(b)
}
fn main() {
    mut x = Counter { value: 5 }
    let slot = make(ref x)
    print(use(ref slot))
    x.value += 1
}""", lib)

    def test_ir_copy_replays_lender_and_field(self):
        from crank_lang.ir.ir_verify import IRInvariantError
        from crank_lang.ir.pass_verify import concrete_calls
        for defect in ("a", "b", "member", "source"):
            with self.subTest(defect=defect), verification("native"):
                ir = self.checked(SOURCE)
                binds = {n.value: n for n in ir.functions["run"].children if n.kind == "bind"}
                if defect in ("a", "b"):
                    ir.binding_info[binds[defect].attrs["binding"]]["origins"].clear()
                elif defect == "member":
                    binds["a"].children[0].value = "missing"
                else:
                    binds["b"].children[0].attrs["binding"] = -1
                with self.assertRaisesRegex(IRInvariantError, "shared trait copy"):
                    concrete_calls(ir, "replay")
