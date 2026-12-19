"""Structural equality of concrete generic fields in a non-generic derive."""
from pathlib import Path
import shutil
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path


ROOT = Path(__file__).resolve().parents[1]


class DerivedGenericFieldsTests(unittest.TestCase):
    def test_derivation_still_requires_a_concrete_head_and_equal_for_local_fields(self):
        for name, code, message in (
            ("generic-head", "E220", "non-generic record or enum"),
            ("mixed-fields", "E237", "Field payload of Event.Data has type Missing"),
        ):
            with self.subTest(case=name):
                path = ROOT / "tests" / "reject" / f"traits-derived-{name}.crk"
                with self.assertRaises(Fault) as caught:
                    compile_path(path)
                self.assertEqual(caught.exception.diagnostic.code, code)
                self.assertIn(message, caught.exception.diagnostic.message)

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang are required")
    def test_derived_and_builtin_equality_on_four_backends(self):
        from tools.checks import fuzz_differential as fuzz

        for path, expected in (
            ("tests/pass/traits-derived-generic-fields.crk", [b"true", b"false", b"false"] * 2),
            ("benchmarks/traits/derived-generic-fields.crk", [b"100"]),
        ):
            with self.subTest(path=path), tempfile.TemporaryDirectory() as folder:
                results = fuzz.execute((ROOT / path).read_text(), folder)
                self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"})
                self.assertFalse(fuzz.divergence(results), results)
                self.assertEqual(results["interpreter"]["status"], "exit:0")
                self.assertEqual(results["interpreter"]["output"].split(), expected)
