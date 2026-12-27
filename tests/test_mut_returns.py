"""-> mut T results: a reference into the one mut parameter, which stays pinned while it is live."""
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import compile_path

ROOT = Path(__file__).resolve().parent
REJECTS = {
    "mut-return-two-mut-params.crk": "E393", "mut-return-not-rooted.crk": "E393",
    "mut-return-outlives-borrow.crk": "E715", "mut-result-catch-fallback.crk": "E111",
    "iteration-for-mut-writes-collection.crk": "E715",
    "iteration-for-mut-item-not-mut.crk": "E397",
    "mut-return-generic-type-mismatch.crk": "E103",
    "iteration-for-mut-map-lends-map.crk": "E715",
    "iteration-for-mut-generic-caller.crk": "E391", "iteration-for-mut-generic-local.crk": "E391",
}


def first_diagnostic(path):
    _, checker, diagnostics, _ = compile_path(path)
    if diagnostics: return diagnostics[0].code
    lower(checker)
    return None


class MutReturnTests(unittest.TestCase):
    def test_forwarding_needs_a_marked_callee(self):
        from unittest.mock import patch
        from crank_lang.frontend import traits
        from crank_lang.frontend.frontend import compile_source

        _, _, checker, diagnostics = compile_source("""
fn pass_through(comptime T: Type, x: T) -> T { return x }
fn forward(comptime T: Type, x: T) -> T { return pass_through(T, x) }
fn main() { print(forward(i32, 7)) }
""")
        self.assertEqual(diagnostics, [])
        with patch.object(traits, "_forwards_type_parameter", wraps=traits._forwards_type_parameter) as scan:
            traits.mark_instance_checked(checker)
            scan.assert_not_called()
        # A mark already present when this pass starts must still propagate.
        checker.functions["pass_through"].attrs["instance_checked"] = True
        traits.mark_instance_checked(checker)
        self.assertTrue(checker.functions["forward"].attrs["instance_checked"])

    def test_reject_fixtures(self):
        for name, code in REJECTS.items():
            with self.subTest(fixture=name):
                self.assertEqual((ROOT / "reject" / name).read_text().splitlines()[0], f"// expect: {code}")
                try: got = first_diagnostic(ROOT / "reject" / name)
                except Fault as error: got = error.diagnostic.code
                self.assertEqual(got, code)

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang are required")
    def test_fixture_agrees_on_four_backends(self):
        from tools.checks import fuzz_differential as fuzz
        with tempfile.TemporaryDirectory() as folder:
            results = fuzz.execute((ROOT / "pass" / "mut-returns.crk").read_text(), folder)
        self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"})
        self.assertFalse(fuzz.divergence(results), results)
        self.assertEqual(results["interpreter"]["output"].decode().split(), ["102", "4"])

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang are required")
    def test_for_mut_over_iter_mut_agrees_on_four_backends(self):
        from tools.checks import fuzz_differential as fuzz
        with tempfile.TemporaryDirectory() as folder:
            results = fuzz.execute((ROOT / "pass" / "iteration-for-mut.crk").read_text(), folder)
        self.assertFalse(fuzz.divergence(results), results)
        self.assertEqual(results["interpreter"]["output"].decode().split(),
                         ["10", "20", "3", "40", "50", "60", "7", "8"])


    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang are required")
    def test_generic_iter_mut_impls_agree_on_four_backends(self):
        from tools.checks import fuzz_differential as fuzz
        expected = {"mut-returns-generic.crk": ["1", "42"], "iteration-for-mut-generic.crk": ["11", "21", "31"],
                    "iteration-map-mut.crk": ["55", "9"], "iteration-buffer-iter.crk": ["3", "15"],
                    "iteration-iter-mut-bound.crk": ["7"], "iteration-for-mut-generic-bound.crk": ["0", "8", "18"],
                    "iteration-for-mut-generic-forward.crk": ["6", "5"]}
        for name, output in expected.items():
            with self.subTest(fixture=name), tempfile.TemporaryDirectory() as folder:
                results = fuzz.execute((ROOT / "pass" / name).read_text(), folder)
                self.assertFalse(fuzz.divergence(results), results)
                self.assertEqual(results["interpreter"]["output"].decode().split(), output)


if __name__ == "__main__":
    unittest.main()
