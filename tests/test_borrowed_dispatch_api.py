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
