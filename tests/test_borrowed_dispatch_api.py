"""Public lowering entry and ordinary host runners, without a test compiler."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from crank_lang.backends.c.backend import build
from crank_lang.backends.c.native_build import host_target
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.frontend.frontend import Fault, compile_source
from crank_lang.frontend.modules import compile_path
from crank_lang.interpreter.runtime import Interpreter
from crank_lang.ir.ir import BorrowedDispatch, lower, lower_with_native_evidence


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "tests/fixtures/borrowed-dispatch-errors.crk"
SELECTION = BorrowedDispatch("Track", ("Counter", "Ledger"))


class BorrowedDispatchAPITests(unittest.TestCase):
    def checked(self, source=SOURCE):
        _, checker, diagnostics, _ = compile_path(source)
        self.assertEqual(diagnostics, [])
        return checker

    def test_selection_does_not_change_subsequent_ordinary_lowering(self):
        checker = self.checked()
        before = lower(checker, stable_bindings=True)
        selected = lower(checker, stable_bindings=True, borrowed_dispatch=BorrowedDispatch("Track", ("Counter",)))
        after = lower(checker, stable_bindings=True)
        self.assertEqual(before.dump(), after.dump())
        self.assertFalse(any(fn.attrs.get("indirect_target") for fn in before.functions.values()))
        self.assertIn("__borrow_thunk_Counter_0", selected.functions)
        self.assertNotIn("__borrow_thunk_Ledger_0", selected.functions)

    def test_multiple_traits_share_inherited_slots_in_either_order(self):
        checker = self.checked(SOURCE.with_name("borrowed-dispatch-traits.crk"))
        increase = BorrowedDispatch("Increase", ("Meter", "Counter"))
        check = BorrowedDispatch("Check", ("Meter",))
        for selection in ((increase, check), (check, increase)):
            with self.subTest(selection=selection):
                ir, evidence = lower_with_native_evidence(checker, borrowed_dispatch=selection)
                # Read.get (inherited twice), Label.id, and the two distinct
                # apply methods with different receiver modes and result ABIs.
                self.assertEqual(sum(name.startswith("__borrow_route_") for name in ir.functions), 4)
                self.assertEqual(sum(name.startswith("__borrow_thunk_Meter_") for name in ir.functions), 4)
                self.assertEqual(sum(name.startswith("__borrow_thunk_Counter_") for name in ir.functions), 2)
                output = []
                Interpreter(ir, output=output.append, native_evidence=evidence).run()
                self.assertEqual(output, ["31"])
        self.assertFalse(any(name.startswith("__borrow_") for name in lower(checker).functions))

    def test_invalid_multi_selection_preserves_checker(self):
        checker = self.checked()
        for selection, error in (((), ValueError), ((SELECTION, SELECTION), ValueError),
                                 ((SELECTION, None), TypeError), ([SELECTION], TypeError),
                                 ((SELECTION, BorrowedDispatch("Unknown", ("Ledger",))), ValueError)):
            with self.subTest(selection=selection), self.assertRaises(error):
                lower(checker, borrowed_dispatch=selection)
        self.assertFalse(any(name.startswith("__borrow_") for name in lower(checker).functions))

    def test_bad_selections(self):
        for records in ((), ("Counter", "Counter")):
            with self.assertRaisesRegex(ValueError, "distinct"):
                BorrowedDispatch("Track", records)
        with self.assertRaises(TypeError):
            BorrowedDispatch(None, ("Counter",))
        with self.assertRaises(TypeError):
            BorrowedDispatch("Track", "Counter")
        checker = self.checked()
        with self.assertRaises(TypeError):
            lower(checker, borrowed_dispatch=True)
        for trait, record, message in (("Unknown", "Ledger", "unknown trait"),
                                       ("Track", "Unknown", "plain concrete record")):
            with self.subTest(trait=trait, record=record), self.assertRaisesRegex(ValueError, message):
                lower(checker, borrowed_dispatch=BorrowedDispatch(trait, (record,)))

    def test_ordinary_diagnostic_precedes_selection(self):
        _, _, checker, diagnostics = compile_source("fn main() { main() }")
        self.assertEqual(diagnostics, [])
        with self.assertRaises(Fault) as ordinary:
            lower(checker)
        with self.assertRaises(Fault) as selected:
            lower(checker, borrowed_dispatch=SELECTION)
        self.assertEqual(ordinary.exception.diagnostic.code, "E712")
        self.assertEqual(ordinary.exception.diagnostic, selected.exception.diagnostic)

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang required")
    def test_same_ir_runs_on_all_four_backends(self):
        self.check_runners(SOURCE, SELECTION)

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang required")
    def test_shared_temporary_evaluates_once(self):
        output = self.check_runners(SOURCE.with_name("borrowed-dispatch-temporary.crk"),
                                    BorrowedDispatch("Read", ("Item",)))
        self.assertEqual(output, ["10 20 2", "7"])

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang required")
    def test_records_and_shared_reference_results(self):
        output = self.check_runners(SOURCE.with_name("borrowed-dispatch-record.crk"),
                                    BorrowedDispatch("Apply", ("Counter",)))
        self.assertEqual(output, ["123", "5", "-2", "-3", "5", "5", "5", "Check.Skipped"])

    def test_selection_preserves_result_borrow_rejections(self):
        source = SOURCE.with_name("borrowed-dispatch-record.crk").read_text()
        selection = BorrowedDispatch("Apply", ("Counter",))
        for change in (
                "let current = Read.current(counter) counter.value += 1",
                "let current = Read.current(Counter { value: 0 })"):
            with self.subTest(change=change):
                _, _, checker, diagnostics = compile_source(
                    source.replace("let current = Read.current(counter)", change))
                self.assertEqual(diagnostics, [])
                with self.assertRaises(Fault) as ordinary:
                    lower(checker)
                with self.assertRaises(Fault) as selected:
                    lower(checker, borrowed_dispatch=selection)
                self.assertEqual(ordinary.exception.diagnostic, selected.exception.diagnostic)

    def test_selection_rejects_secondary_loans_and_owners(self):
        for param in ("ref i32", "mut i32", "Buffer(u8)"):
            with self.subTest(param=param):
                _, _, checker, diagnostics = compile_source(f"""
type Item {{ value: i32 }}
trait Skip {{ fn skip(self: ref Self, data: {param}) {{}} }}
impl Skip for Item {{}}
fn main() {{}}
""")
                self.assertEqual(diagnostics, [])
                with self.assertRaisesRegex(ValueError, "by-value scalar or plain record"):
                    lower(checker, borrowed_dispatch=BorrowedDispatch("Skip", ("Item",)))

    def test_selection_rejects_mutable_reference_results(self):
        _, _, checker, diagnostics = compile_source("""
type Item { value: i32 }
trait Access { fn item(self: mut Self) -> mut i32 }
impl Access for Item { fn item(self: mut Self) -> mut i32 { return mut self.value } }
fn main() {}
""")
        self.assertEqual(diagnostics, [])
        with self.assertRaisesRegex(ValueError, "mutable reference results"):
            lower(checker, borrowed_dispatch=BorrowedDispatch("Access", ("Item",)))

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang required")
    def test_shared_slices_on_all_four_backends(self):
        output = self.check_runners(SOURCE.with_name("borrowed-dispatch-slice.crk"),
                                    BorrowedDispatch("Read", ("Line", "Grid")))
        self.assertEqual(output, ["8 15 7 11", "16", "3 9", "ReadError.Empty"])

    def test_selection_preserves_slice_borrow_rejections(self):
        source = SOURCE.with_name("borrowed-dispatch-slice.crk").read_text()
        selection = BorrowedDispatch("Read", ("Line", "Grid"))
        for change in (
                "let a = Read.tail(line) line.data[1] = 99",
                "let a = Read.tail(Line { data: [3]i32 { 4, 8, 15 } })"):
            with self.subTest(change=change):
                _, _, checker, diagnostics = compile_source(
                    source.replace("let a = Read.tail(line)", change))
                self.assertEqual(diagnostics, [])
                with self.assertRaises(Fault) as ordinary:
                    lower(checker)
                with self.assertRaises(Fault) as selected:
                    lower(checker, borrowed_dispatch=selection)
                self.assertEqual(ordinary.exception.diagnostic, selected.exception.diagnostic)

    def test_selection_rejects_immediate_slice_result_from_temporary(self):
        source = SOURCE.with_name("borrowed-dispatch-slice.crk").read_text()
        source = source.replace("let a = Read.tail(line)",
                                "print(Read.tail(Line { data: [3]i32 { 4, 8, 15 } }).len)\n"
                                "    let a = Read.tail(line)")
        _, _, checker, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [])
        lower(checker)
        with self.assertRaisesRegex(ValueError, "borrowed results require an addressable receiver"):
            lower(checker, borrowed_dispatch=BorrowedDispatch("Read", ("Line", "Grid")))

    def test_selection_rejects_slice_result_from_exclusive_receiver(self):
        _, _, checker, diagnostics = compile_source("""
type Item { value: i32 }
trait Read { fn bytes(self: mut Self) -> []u8 { return view("static") } }
impl Read for Item {}
fn main() {}
""")
        self.assertEqual(diagnostics, [])
        with self.assertRaisesRegex(ValueError, "borrowed results require a shared receiver"):
            lower(checker, borrowed_dispatch=BorrowedDispatch("Read", ("Item",)))

    def check_runners(self, source, selection):
        checker = self.checked(source)
        expected, actual = [], []
        Interpreter(lower(checker), output=expected.append).run()
        ir, evidence = lower_with_native_evidence(checker, borrowed_dispatch=selection)
        self.assertTrue(evidence.certifies(ir))
        self.assertTrue(any(fn.attrs.get("indirect_target") for fn in ir.functions.values()))
        Interpreter(ir, output=actual.append, native_evidence=evidence).run()
        self.assertEqual(actual, expected)
        with tempfile.TemporaryDirectory() as work:
            clang, direct = Path(work) / "clang", Path(work) / "direct"
            build(ir, clang)
            build_direct(ir, direct)
            runner = ROOT / "runtime/js/wasm-call.mjs"
            for cmd in ([clang / host_target().program_name], ["node", runner, clang], ["node", runner, direct]):
                with self.subTest(command=cmd):
                    output = subprocess.check_output(cmd, timeout=30, text=True)
                    self.assertEqual(output.splitlines(), expected)
        return actual
