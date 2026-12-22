"""A record containing an exclusive dynamic receiver cannot duplicate its loan."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower
from crank_lang.ir.pass_verify import verification


SOURCE = (Path(__file__).parent / "pass" / "dyn-exclusive-field.crk").read_text()
PRELUDE = SOURCE.split("fn run")[0]
INIT = "Slot { item: dyn(Update, mut x), count: 2 }"
BIND = "mut x = Counter { value: 4 } let s = " + INIT + " "


class ExclusiveFieldTests(unittest.TestCase):
    def checked(self, source):
        with TemporaryDirectory() as work, verification("native"):
            path = Path(work) / "main.crk"
            path.write_text(source)
            _, checker, diagnostics, _ = compile_path(path)
            if diagnostics:
                error = diagnostics[0]
                raise Fault(error.code, error.message, error.token, error.hint)
            lower(checker)

    def rejected(self, source, code):
        with self.assertRaises(Fault) as failed:
            self.checked(PRELUDE + source + "\nfn main() {}")
        self.assertEqual(failed.exception.diagnostic.code, code, failed.exception.diagnostic)

    def test_calls_and_deferred_writes(self):
        self.checked(SOURCE)
        self.checked(PRELUDE + "fn main() { " + BIND + "defer bump(mut s.item) bump(mut s.item) }")

    def test_access_conflicts_through_last_use(self):
        for body in ("print(x.value) bump(mut s.item)", "x.value += 1 print(Update.get(s.item))",
                     "defer bump(mut s.item) print(x.value)",
                     "let v: mut dyn Update = dyn(Update, mut x) bump(mut s.item) bump(mut v)"):
            with self.subTest(body=body):
                self.rejected("fn f() { " + BIND + body + " }", "E172")

    def test_no_copy_extraction_or_escape(self):
        for body in ("let copy = s", "let v = s.item", "take(s)", "let copy = s.item.env"):
            with self.subTest(body=body):
                self.rejected("fn take(v: Slot) {} fn f() { " + BIND + body + " }", "E171")
        self.rejected("fn f() -> Slot { " + BIND + "return s }", "E171")
        self.rejected("fn f(x: mut Counter) -> Slot { return " + INIT + " }", "E171")
        self.rejected("fn f() { " + BIND.replace("let s", "mut s") + " }", "E171")

    def test_shared_container_cannot_manufacture_exclusivity(self):
        self.rejected("fn f(s: ref Slot) { bump(mut s.item) }", "E171")
        self.rejected("fn invoke(f: ref fn()) { f() } fn g() { " + BIND +
                      "invoke(fn [copy s]() { bump(mut s.item) }) }", "E171")

    def test_sibling_alias_conflicts(self):
        self.rejected("fn f() { " + BIND.replace("count: 2", "count: x.value") + " }", "E172")
        self.rejected("""type Pair { left: mut dyn Update, right: mut dyn Update }
fn f(x: mut Counter) {
    let both = Pair { left: dyn(Update, mut x), right: dyn(Update, mut x) }
}""", "E172")
