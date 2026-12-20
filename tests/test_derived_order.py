"""Field-derived Ordered is checked against the resolved trait and normal dispatch."""
from pathlib import Path
import shutil
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path


ROOT = Path(__file__).resolve().parents[1]


class DerivedOrderTests(unittest.TestCase):
    def test_derivation_failures(self):
        for case, code, message, line in (
            ("field", "E223", "Field label of Key has type str", 3),
            ("bound", "E223", "Variant Item.Value has type Box(str)", 7),
            ("payload", "E223", "Field data of Item.Value has type Missing", 4),
            ("equal", "E229", "requires an impl of Equal", 4),
            ("duplicate", "E226", "Conflicting impls", 6),
        ):
            with self.subTest(case=case):
                path = ROOT / "tests" / "reject" / f"traits-derived-order-{case}.crk"
                try:
                    _, _, diagnostics, _ = compile_path(path)
                except Fault as fault:
                    diagnostics = [fault.diagnostic]
                self.assertEqual(len(diagnostics), 1, diagnostics)
                diagnostic = diagnostics[0]
                self.assertEqual(diagnostic.code, code)
                self.assertIn(message, diagnostic.message)
                self.assertEqual(diagnostic.token.line, line)

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang are required")
    def test_order_on_four_backends(self):
        from tools.checks import fuzz_differential as fuzz

        path = ROOT / "tests" / "pass" / "traits-derived-order.crk"
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "support").mkdir()
            shutil.copy(path.parent / "support" / "derived_order.crk", Path(folder) / "support")
            results = fuzz.execute(path.read_text(), folder)
        self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"})
        self.assertFalse(fuzz.divergence(results), results)
        self.assertEqual(results["interpreter"]["status"], "exit:0")
        self.assertEqual(results["interpreter"]["output"].split(), [b"true", b"false", b"true"])
