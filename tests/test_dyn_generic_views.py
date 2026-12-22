"""Specialization must keep the original receiver loan, including across modules."""
from pathlib import Path
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower
from crank_lang.ir.pass_verify import verification


SOURCE = (Path(__file__).parent / "fixtures/dyn-generic-views.crk").read_text()
API, BODY = SOURCE.split("fn main() {}")
IMPORTS = "import lib.{Read, Add, Counter, Slot, make, read, via, local, apply}\n"


class GenericViewTests(unittest.TestCase):
    def checked(self, source, library=None):
        with tempfile.TemporaryDirectory() as work, verification("native"):
            path = Path(work) / "main.crk"
            if library is not None:
                path.with_name("lib.crk").write_text(library)
            path.write_text(source)
            _, checker, diagnostics, _ = compile_path(path)
            if diagnostics:
                error = diagnostics[0]
                raise Fault(error.code, error.message, error.token, error.hint)
            lower(checker)

    def imported(self, body):
        public = "".join(("pub " if line.startswith(("fn ", "type ", "trait ")) else "") + line
                         for line in API.splitlines(keepends=True))
        self.checked(IMPORTS + "fn main() {}\n" + body, public)

    def test_import_and_specialize(self):
        self.checked(SOURCE)
        self.imported(BODY)

    def test_copy_and_defer_keep_the_imported_lender_pinned(self):
        for use in ("let copy = box x.value += 1 print(via(i32, copy))",
                    "defer print(Read.get(box.item)) x.value += 1"):
            with self.subTest(use=use), self.assertRaises(Fault) as failed:
                self.imported("fn bad() { mut x = Counter { value: 0 } let box = make(i32, ref x, 1) " + use + " }")
            self.assertEqual(failed.exception.diagnostic.code, "E715")

    def test_cannot_return_a_local_receiver(self):
        with self.assertRaises(Fault) as failed:
            self.imported("fn bad() -> Slot(bool) { let x = Counter { value: 0 } return make(bool, ref x, true) }")
        self.assertEqual(failed.exception.diagnostic.code, "E713")

    def test_exclusive_generic_sibling_cannot_use_the_same_receiver(self):
        for args in ("Counter, ", ""):
            with self.subTest(args=args), self.assertRaises(Fault) as failed:
                self.imported("fn bad() { mut x = Counter { value: 0 } apply(" + args + "dyn(Add, mut x), 1, x) }")
            self.assertEqual(failed.exception.diagnostic.code, "E171")

    def test_unused_template_still_checks_the_trait(self):
        with self.assertRaises(Fault) as failed:
            self.checked("type Bad(comptime T: Type) { item: ref dyn Missing, tag: T } fn main() {}")
        self.assertEqual(failed.exception.diagnostic.code, "E220")
