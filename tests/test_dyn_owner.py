"""A shared dynamic receiver never takes ownership of its lender."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from crank_lang.interpreter.runtime import Interpreter
from crank_lang.ir.ir import lower
from crank_lang.ir.pass_verify import verification

SOURCE = Path(__file__).parent / "pass" / "dyn-owner.crk"


class OwnerViewTests(unittest.TestCase):
    def reject(self, text, expected):
        with TemporaryDirectory() as work:
            path = Path(work) / "main.crk"
            path.write_text(text)
            _, checker, diagnostics, _ = compile_path(path)
            if diagnostics:
                self.assertEqual(diagnostics[0].code, expected, diagnostics)
            else:
                with self.assertRaises(Fault) as failed:
                    lower(checker)
                self.assertEqual(failed.exception.diagnostic.code, expected)

    def test_cleanup_runs_once_after_the_last_deferred_use(self):
        with verification("native"):
            ir = lower(compile_path(SOURCE)[1])
            lines = []
            Interpreter(ir, lines.append).run()
            self.assertEqual(lines, ["9", "8", "19"])

    def test_consume_must_wait_for_both_direct_and_returned_loans(self):
        for maker in ("dyn(Read, ref p)", "lend(p)"):
            source = SOURCE.read_text().replace("lend(p)", maker)
            with self.subTest(maker=maker):
                early = source.replace("let result =", "let value = take(move p) let result =")
                self.reject(early.replace("result + take(move p)", "result + value"), "E172")
                self.reject(source.replace("let result =", "defer show(item) let result ="), "E172")

    def test_moving_the_cleanup_lender_before_defer_runs_is_illegal(self):
        self.reject(SOURCE.read_text().replace("return result +", "let copy = move t return result +"), "E172")

    def test_cannot_erase_a_cleanup_record_with_borrowed_storage(self):
        self.reject(SOURCE.read_text().split("fn run")[0] + """
type Guard { data: []u8 }
impl cleanup.Cleanup for Guard { fn cleanup(self: mut Self) { print(self.data.len) } }
impl Read for Guard { fn get(self: ref Self) -> i32 { return self.data.len as i32 } }
fn borrow(g: ref Guard) -> ref dyn Read { return dyn(Read, ref g) }
fn main() {}
""", "E228")

    def test_owner_is_still_disallowed_as_a_by_value_argument_or_result(self):
        for method in ("fn use(self: ref Self, p: Packet)", "fn use(self: ref Self) -> Packet"):
            with self.subTest(method=method):
                self.reject(SOURCE.read_text() + "\ntrait Bad { " + method + " } fn bad(s: ref dyn Bad) {}", "E228")
