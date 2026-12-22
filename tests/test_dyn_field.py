"""Shared dynamic receivers use the stored-view lifetime rules."""
from pathlib import Path
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower
from crank_lang.ir.pass_verify import verification


SOURCE = (Path(__file__).parent / "pass" / "dyn-field.crk").read_text()
PRELUDE = SOURCE.split("fn run")[0]
LOCAL = "Slot { item: dyn(Read, ref x), tag: 0 }"


class SharedDynFieldTests(unittest.TestCase):
    def checked(self, source):
        with tempfile.TemporaryDirectory() as work, verification("native"):
            path = Path(work) / "main.crk"
            path.write_text(source)
            _, checker, diagnostics, _ = compile_path(path)
            if diagnostics:
                error = diagnostics[0]
                raise Fault(error.code, error.message, error.token, error.hint)
            return lower(checker)

    def rejected(self, source, code):
        with self.assertRaises(Fault) as failed:
            self.checked(PRELUDE + source + "\nfn main() {}")
        self.assertEqual(failed.exception.diagnostic.code, code, failed.exception.diagnostic)

    def test_return_and_local_fields_verify(self):
        self.checked(SOURCE)

    def test_local_or_value_argument_is_not_caller_storage(self):
        for body in ("fn f() -> Slot { let x = Counter { value: 3 } return " + LOCAL + " }",
                     "fn f(x: Counter) -> Slot { return " + LOCAL + " }",
                     "fn f() -> Slot { let x = Counter { value: 3 } return make(ref x) }"):
            with self.subTest(body=body):
                self.rejected(body, "E713")
        self.rejected("fn f() { let s = make(Counter { value: 1 }) print(Read.get(s.item)) }", "E171")

    def test_storage_pinned_across_calls_copies_and_deferred_reads(self):
        for init in (LOCAL, "make(ref x)"):
            for action in ("x.value += 1 print(Read.get(s.item))",
                           "let a = s x.value += 1 print(read(a.item))",
                           "defer print(Read.get(s.item)) x.value += 1"):
                with self.subTest(init=init, action=action):
                    self.rejected("fn f() { mut x = Counter { value: 1 } let s = " + init + " " + action + " }", "E715")

    def test_field_loans_cover_siblings(self):
        self.rejected("""fn pair(s: ref dyn Read, x: mut Counter) { x.value += 1 print(Read.get(s)) }
fn f() { mut x = Counter { value: 1 } let s = make(ref x) pair(s.item, mut x) }""", "E112")
        self.rejected("""fn write(x: mut Counter) -> i32 { x.value += 1 return 1 }
fn f() {
    mut x = Counter { value: 1 }
    let s = Slot { item: dyn(Read, ref x), tag: write(mut x) }
    print(Read.get(s.item))
}""", "E172")

    def test_descriptor_is_never_exposed(self):
        for action in ("let y = s.item", "print(s.item.env)", "let y = Slot { item: s.item, tag: 1 }"):
            with self.subTest(action=action):
                self.rejected("fn f() { let x = Counter { value: 1 } let s = make(ref x) " + action + " }", "E171")
        self.rejected("type Bad { item: mut ref dyn Read }", "E171")
        self.rejected("type Bad(comptime T: Type) { item: ref dyn Read, tag: T }", "E171")
