"""A projected receiver must continue to borrow its enclosing record."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower
from crank_lang.ir.pass_verify import verification

SOURCE = Path(__file__).parent / "pass" / "dyn-projection.crk"
API = SOURCE.read_text().split("fn run")[0] + "fn show(v: ref dyn Read) { print(get(v)) }\n"
VALUE = "State { tag: 1, row: Row { counter: Counter { value: 7 } } }"
SHARED = "let v: ref dyn Read = dyn(Read, ref s.row.counter) "
MUT = "let v: mut dyn Update = dyn(Update, mut s.row.counter) "


class DynProjectionTests(unittest.TestCase):
    def reject(self, code, body, setup=None):
        setup = setup or f"mut s = {VALUE} "
        with TemporaryDirectory() as work:
            path = Path(work) / "main.crk"
            path.write_text(API + "fn main() { " + setup + body + " }")
            _, checker, diagnostics, _ = compile_path(path)
            if diagnostics:
                self.assertEqual(diagnostics[0].code, code, diagnostics)
            else:
                with self.assertRaises(Fault) as failed:
                    lower(checker)
                self.assertEqual(failed.exception.diagnostic.code, code)

    def test_projected_loans_pin_parent_until_last_use(self):
        for body in (
                SHARED + "s.row.counter.value += 1 print(get(v))",
                SHARED + "defer show(v) change(mut s)",
                SHARED + f"s = {VALUE} print(get(v))",
                SHARED + "add(dyn(Update, mut s.row.counter), 2) print(get(v))",
                MUT + "print(s.row.counter.value) add(mut v, 3)",
                MUT + "defer add(mut v, 2) s.row.counter.value += 1",
                MUT + "change(mut s) add(mut v, 2)",
                MUT + "print(get(dyn(Read, ref s.row.counter))) add(mut v, 2)"):
            with self.subTest(body=body):
                self.reject("E172", body)

    def test_requires_addressable_record_and_writable_parent(self):
        self.reject("E110", MUT, f"let s = {VALUE} ")
        self.reject("E171", f"let v: ref dyn Read = dyn(Read, ref {VALUE}.row.counter)")
        self.reject("E171", "mut rows = [1]Row { s.row } let v: mut dyn Update = dyn(Update, mut rows[0].counter)")

    def test_owner_is_not_a_plain_receiver_path(self):
        with TemporaryDirectory() as work:
            path = Path(work) / "main.crk"
            path.write_text(API + """
type Owner { data: Buffer(u8), row: Row }
fn borrow(s: ref Owner) -> i32 { return get(dyn(Read, ref s.row.counter)) }
fn main() {}
""")
            self.assertEqual(compile_path(path)[2][0].code, "E171")

    def test_projection_survives_ir_verification(self):
        with verification("native"):
            _, checker, diagnostics, _ = compile_path(SOURCE)
            self.assertEqual(diagnostics, [])
            lower(checker)
