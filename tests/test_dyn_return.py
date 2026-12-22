"""Returned shared trait loans must retain exactly the caller's storage."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import concrete_calls, verification

SOURCE = Path(__file__).parent / "pass" / "dyn-return.crk"
API = SOURCE.read_text().split("fn run")[0]
BIND = "mut c = Counter { value: 3 } let first: ref dyn Read = lend(c) "


class DynReturnTests(unittest.TestCase):
    def reject(self, source, code):
        with TemporaryDirectory() as work:
            path = Path(work) / "main.crk"
            path.write_text(API + source)
            _, checker, diagnostics, _ = compile_path(path)
            if diagnostics:
                self.assertEqual(diagnostics[0].code, code, diagnostics)
            else:
                from crank_lang.frontend.frontend import Fault
                with self.assertRaises(Fault) as failed:
                    lower(checker)
                self.assertEqual(failed.exception.diagnostic.code, code)

    def test_only_the_shared_parameter_may_escape(self):
        for param, body, code in (
                ("c: Counter", "return dyn(Read, ref c)", "E171"),
                ("c: mut Counter", "return dyn(Read, ref c)", "E171"),
                ("c: ref Counter, d: mut Counter", "return dyn(Read, ref c)", "E171"),
                ("c: ref Counter", "let d = c return dyn(Read, ref d)", "E713"),
                ("c: ref Counter", "if true { let c = Counter { value: 0 } return dyn(Read, ref c) } return dyn(Read, ref c)", "E713"),
                ("v: ref dyn Read", BIND + "return first", "E713")):
            with self.subTest(param=param, body=body):
                self.reject(f"fn bad({param}) -> ref dyn Read {{ {body} }} fn main() {{}}", code)

    def test_live_and_deferred_loans_block_mutation(self):
        for body in ("c.value += 1 print(Read.get(first))",
                     "let second: ref dyn Read = forward(first) c.value += 1 print(Read.get(second))",
                     "defer show(first) c = Counter { value: 5 }"):
            with self.subTest(body=body):
                self.reject("fn show(v: ref dyn Read) { print(Read.get(v)) } fn main() { " + BIND + body + " }", "E172")

    def test_no_temporary_copy_or_untracked_result(self):
        for body in ("let bad = lend(c)", "let bad: ref dyn Read = lend(Counter { value: 0 })",
                     "let bad: ref dyn Read = forward(lend(c))", "let bad = first", "print(first.env)"):
            with self.subTest(body=body):
                self.reject("fn main() { " + BIND + body + " }", "E171")

    def test_corrupted_lender_and_forwarding_metadata(self):
        for defect in ("lend", "forward", "first", "second"):
            with self.subTest(defect=defect), verification("native"):
                ir = lower(compile_path(SOURCE)[1])
                if defect in {"lend", "forward"}:
                    value = ir.functions[defect].children[0].children[0]
                    if defect == "lend":
                        value = value.children[1]
                    value.attrs["binding"] = -1
                else:
                    bind = next(n for n in ir.functions["run"].children if n.value == defect)
                    ir.binding_info[bind.attrs["binding"]]["origins"].clear()
                with self.assertRaisesRegex(IRInvariantError, "lender"):
                    concrete_calls(ir, "replay")

    def test_imported_shared_result(self):
        library = API.replace("trait Read", "pub trait Read").replace("type Counter", "pub type Counter")
        library = library.replace("fn lend", "pub fn lend").replace("fn forward", "pub fn forward")
        with TemporaryDirectory() as work, verification("native"):
            path = Path(work) / "main.crk"
            path.with_name("lib.crk").write_text(library)
            path.write_text("import lib.{Read, Counter, lend, forward}\n" + SOURCE.read_text()[len(API):])
            _, checker, diagnostics, _ = compile_path(path)
            self.assertEqual(diagnostics, [])
            lower(checker)

    def test_imported_field_and_return_keep_independent_last_uses(self):
        library = API.replace("trait Read", "pub trait Read").replace("type Counter", "pub type Counter")
        library = library.replace("fn lend", "pub fn lend").replace("fn forward", "pub fn forward")
        library += """pub type Slot { item: ref dyn Read }
pub fn make(c: ref Counter) -> Slot { return Slot { item: dyn(Read, ref c) } }
"""
        body = """import lib.{Read, Counter, Slot, make, lend, forward}
fn main() {
    mut c = Counter { value: 17 }
    let slot = make(ref c)
    let first: ref dyn Read = lend(c)
    let second: ref dyn Read = forward(first)
    print(Read.get(slot.item))
    print(Read.get(second))
    c.value += 1
}
"""
        with TemporaryDirectory() as work, verification("native"):
            path = Path(work) / "main.crk"
            path.with_name("lib.crk").write_text(library)
            path.write_text(body)
            _, checker, diagnostics, _ = compile_path(path)
            self.assertEqual(diagnostics, [])
            lower(checker)
            for view, code in (("slot.item", "E715"), ("second", "E172")):
                with self.subTest(view=view):
                    use = f"print(Read.get({view}))"
                    path.write_text(body.replace(use, "c.value += 1 " + use))
                    from crank_lang.frontend.frontend import Fault
                    _, checker, diagnostics, _ = compile_path(path)
                    self.assertEqual(diagnostics, [])
                    with self.assertRaises(Fault) as failed:
                        lower(checker)
                    self.assertEqual(failed.exception.diagnostic.code, code)
