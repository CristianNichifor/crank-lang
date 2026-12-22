"""Exclusive generic record fields must keep their loan in every specialization."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower
from crank_lang.ir.pass_verify import verification


SOURCE = (Path(__file__).parent / "fixtures/dyn-exclusive-generic.crk").read_text()
API = SOURCE.split("fn run")[0]
INIT = "Slot { item: dyn(Update, mut c), count: tag }"
BIND = "let box: Slot(T) = " + INIT + " "


class ExclusiveGenericTests(unittest.TestCase):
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
            lower(checker)

    def rejected(self, source, code="E171"):
        with self.assertRaises(Fault) as failed:
            self.checked(API + source + "\nfn main() {}")
        self.assertEqual(failed.exception.diagnostic.code, code, failed.exception.diagnostic)

    def test_imported_instances(self):
        public = "".join(("pub " if line.startswith(("fn ", "type ", "trait ")) else "") + line
                         for line in API.splitlines(keepends=True))
        self.checked(SOURCE.replace(API, "import lib.{Update, Counter, Slot, bump}\n"), public)

    def test_unused_template_enforces_exclusivity(self):
        for body in ("let copy = box", "let v = box.item", "invoke(fn [copy box]() { bump(mut box.item) })"):
            with self.subTest(body=body):
                self.rejected("fn invoke(f: ref fn()) { f() } fn bad(comptime T: Type, c: mut Counter, tag: T) { "
                              + BIND + body + " }")
        self.rejected("fn bad(comptime T: Type, c: mut Counter, tag: T) -> Slot(T) { return " + INIT + " }")
        self.rejected("fn bad(comptime T: Type, box: ref Slot(T)) { bump(mut box.item) }")

    def test_concrete_local_loan(self):
        start = "fn bad() { mut c = Counter { value: 1 } let tag: i32 = 0 " + BIND.replace("Slot(T)", "Slot(i32)")
        self.rejected(start + "let copy = box }")
        self.rejected(start.replace("let box", "mut box") + " }")
        self.rejected(start + "defer bump(mut box.item) print(c.value) }", "E172")
        self.rejected(start + "c.value += 1 bump(mut box.item) }", "E172")
