"""Mutable-alias returns expand to the place they name before any backend runs."""
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from frontend import Fault
from ir import lower
from modules import compile_path

ROOT = Path(__file__).resolve().parent
REJECTS = {
    "mut-return-two-mut-params.uni": "E393", "mut-return-not-rooted.uni": "E393",
    "mut-return-computes.uni": "E394", "mut-return-plain-call.uni": "E395",
    "mut-return-computed-argument.uni": "E396", "mut-return-outlives-borrow.uni": "E172",
    "iteration-for-mut-reads-collection.uni": "E172",
    "iteration-for-mut-item-not-mut.uni": "E397",
    "mut-return-value-comptime.uni": "E394", "mut-return-generic-type-mismatch.uni": "E103",
    "iteration-for-mut-map-reads-map.uni": "E172", "iteration-for-mut-map-without-iter-mut.uni": "E391",
    "iteration-for-mut-generic-caller.uni": "E391", "iteration-for-mut-generic-local.uni": "E391",
}


def first_diagnostic(path):
    _, checker, diagnostics, _ = compile_path(path)
    if diagnostics: return diagnostics[0].code
    lower(checker)
    return None


class MutReturnTests(unittest.TestCase):
    def test_reject_fixtures(self):
        for name, code in REJECTS.items():
            with self.subTest(fixture=name):
                self.assertEqual((ROOT / "reject" / name).read_text().splitlines()[0], f"// expect: {code}")
                try: got = first_diagnostic(ROOT / "reject" / name)
                except Fault as error: got = error.diagnostic.code
                self.assertEqual(got, code)

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang are required")
    def test_fixture_agrees_on_four_backends(self):
        import fuzz_differential as fuzz
        with tempfile.TemporaryDirectory() as folder:
            results = fuzz.execute((ROOT / "pass" / "mut-returns.uni").read_text(), folder)
        self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"})
        self.assertFalse(fuzz.divergence(results), results)
        self.assertEqual(results["interpreter"]["output"].decode().split(), ["102", "4"])

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang are required")
    def test_for_mut_over_iter_mut_agrees_on_four_backends(self):
        import fuzz_differential as fuzz
        with tempfile.TemporaryDirectory() as folder:
            results = fuzz.execute((ROOT / "pass" / "iteration-for-mut.uni").read_text(), folder)
        self.assertFalse(fuzz.divergence(results), results)
        self.assertEqual(results["interpreter"]["output"].decode().split(),
                         ["10", "20", "3", "40", "50", "60", "7", "8"])


    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang are required")
    def test_generic_iter_mut_impls_agree_on_four_backends(self):
        import fuzz_differential as fuzz
        expected = {"mut-returns-generic.uni": ["1", "42"], "iteration-for-mut-generic.uni": ["11", "21", "31"],
                    "iteration-map-mut.uni": ["55", "9"], "iteration-buffer-iter.uni": ["3", "15"],
                    "iteration-iter-mut-bound.uni": ["7"], "iteration-for-mut-generic-bound.uni": ["0", "8", "18"],
                    "iteration-for-mut-generic-forward.uni": ["6", "5"]}
        for name, output in expected.items():
            with self.subTest(fixture=name), tempfile.TemporaryDirectory() as folder:
                results = fuzz.execute((ROOT / "pass" / name).read_text(), folder)
                self.assertFalse(fuzz.divergence(results), results)
                self.assertEqual(results["interpreter"]["output"].decode().split(), output)


if __name__ == "__main__":
    unittest.main()
