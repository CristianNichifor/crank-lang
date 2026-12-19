"""Opt-in indirect calls during a normal build."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.native_build import host_target


ROOT = Path(__file__).resolve().parents[1]
PROGRAM = ROOT / "tests/fixtures/borrowed-dispatch-errors.crk"
DIRECT = ("--target", "wasm", "--wasm-backend", "direct")
FLAG = "--borrowed-dispatch"


class BorrowedDispatchCliTests(unittest.TestCase):
    def build(self, output, *options, source=PROGRAM):
        return subprocess.run([sys.executable, ROOT / "crank", "build", source, "-o", output,
                               "--build-facts", *options], text=True, capture_output=True, timeout=60)

    def test_bad_selections_and_lifetime_checks(self):
        with tempfile.TemporaryDirectory() as folder:
            for args, message in [((FLAG, "Track=Counter,"), "expects TRAIT"),
                                  ((FLAG, "Track=Counter,Counter"), "distinct"),
                                  ((FLAG, "Track=Counter", FLAG, "Track=Ledger"), "one selection per distinct trait"),
                                  ((FLAG, "Track=Counter", FLAG, "Missing=Ledger"), "unknown trait"),
                                  ((FLAG, "Missing=Counter"), "unknown trait"),
                                  ((FLAG, "Track=Missing"), "plain concrete record")]:
                with self.subTest(options=args):
                    result = self.build(folder, *DIRECT, *args)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(message, result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
            result = self.build(folder, *DIRECT, FLAG, "Track=Counter", source=ROOT / "tests/reject/arena-escape.crk")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("E172", result.stderr)
            self.assertFalse(list(Path(folder).iterdir()))

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang required")
    def test_multiple_traits_across_compiled_backends(self):
        source = PROGRAM.with_name("borrowed-dispatch-traits.crk")
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            for backend in (("--target", "both"), DIRECT):
                result = self.build(output, *backend, FLAG, "Increase=Meter,Counter",
                                    FLAG, "Check=Meter", source=source)
                self.assertEqual(result.returncode, 0, result.stderr)
                facts = json.loads((output / "build.json").read_text())
                self.assertEqual(facts["borrowed_dispatch"], [
                    {"trait": "Increase", "records": ["Meter", "Counter"]},
                    {"trait": "Check", "records": ["Meter"]},
                ])
                wasm = ["node", ROOT / "runtime/js/wasm-call.mjs", output]
                self.assertEqual(subprocess.check_output(wasm, text=True, timeout=30), "31\n")
                if backend != DIRECT:
                    native = [output / host_target().program_name]
                    self.assertEqual(subprocess.check_output(native, text=True, timeout=30), "31\n")

    def test_selection_is_per_build(self):
        with tempfile.TemporaryDirectory() as folder:
            for options in ((FLAG, "Track=Counter"), ()):
                result = self.build(folder, *DIRECT, *options)
                self.assertEqual(result.returncode, 0, result.stderr)
                ir = (Path(folder) / "module.ir.json").read_text()
                self.assertEqual("__borrow_thunk_Counter_" in ir, bool(options))
                self.assertNotIn("__borrow_thunk_Ledger_", ir)
                facts = json.loads((Path(folder) / "build.json").read_text())
                self.assertEqual("borrowed_dispatch" in facts, bool(options))

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang required")
    def test_native_and_wasm_agree_with_static_dispatch(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            run_wasm = ["node", ROOT / "runtime/js/wasm-call.mjs", output]
            result = self.build(output, *DIRECT)
            self.assertEqual(result.returncode, 0, result.stderr)
            expected = subprocess.check_output(run_wasm, text=True, timeout=30)
            self.assertIn("Write.Negative", expected)
            for backend in (("--target", "both"), DIRECT):
                result = self.build(output, *backend, FLAG, "Track=Counter,Ledger")
                self.assertEqual(result.returncode, 0, result.stderr)
                facts = json.loads((output / "build.json").read_text())
                self.assertEqual(facts["borrowed_dispatch"], {"trait": "Track", "records": ["Counter", "Ledger"]})
                ir = (output / "module.ir.json").read_text()
                for name in ("Counter", "Ledger"):
                    self.assertIn("__borrow_thunk_" + name + "_", ir)
                self.assertEqual(subprocess.check_output(run_wasm, text=True, timeout=30), expected)
                if backend != DIRECT:
                    actual = subprocess.check_output([output / host_target().program_name], text=True, timeout=30)
                    self.assertEqual(actual, expected)
