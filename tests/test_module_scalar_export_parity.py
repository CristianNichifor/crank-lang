"""The opt-in scalar export path must agree with a fresh compiler across edits."""
from pathlib import Path
import shutil
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.incremental import module_c
from tools.bench.benchmark_semantic_session import compile_fresh_stable
from tools.bench.module_edit import ModuleEditSession


FIXTURE = Path(__file__).parent / "fixtures" / "session_aggregates"
SCALARS = '''export extern "C" fn adjust_value(value: i32) -> i32 { return value + 1 }
export extern "C" fn is_positive(value: i32) -> bool { return value > 0 }
'''


class ScalarExportParityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.entry = self.root / "vector-ops.crk"
        self.session = ModuleEditSession(scalar_exports=True)
        self.addCleanup(self.session.close)

    def check_bundle(self, result):
        self.assertIsNone(self.session.stats["fallback"])
        self.assertEqual(result.body_hits, 0)
        self.assertIsNone(module_c.difference(result, module_c.clean(self.session.published()[0])))

    def compile(self):
        result = self.session.compile(self.entry)
        self.check_bundle(result)
        self.assertIs(self.session.verify_ir(result.ir), result.ir)
        return result

    def assert_same_generation(self, prior):
        for old, new in zip(prior, self.session.published(), strict=True):
            self.assertIs(new, old)

    def test_aggregate_fixture_edits_and_reversal(self):
        shutil.copytree(FIXTURE, self.root, dirs_exist_ok=True)
        self.entry = self.root / "main.crk"
        original = self.entry.read_text()
        cold = self.compile()
        self.assertEqual(set(cold.ir.exports), {"scalar_adjust"})
        warm = self.compile()
        self.assertEqual(self.session.stats["checked"], 0)
        self.assertGreater(self.session.stats["reused"], 0)
        self.assertIsNone(module_c.difference(cold, warm))

        edited = original.replace("return value + 1", "return value + 2")
        self.assertNotEqual(original, edited)
        self.entry.write_text(edited)
        changed = self.compile()
        self.assertEqual(self.session.stats["checked"], 1)
        self.assertGreater(self.session.stats["reused"], 0)
        self.assertNotEqual(cold.source, changed.source)

        prior = self.session.published()
        self.entry.write_text(edited.replace("return value + 2", "return missing"))
        with self.assertRaises(Fault) as actual:
            self.session.compile(self.entry)
        with self.assertRaises(Fault) as expected:
            compile_fresh_stable(self.entry)
        self.assertEqual(actual.exception.diagnostic, expected.exception.diagnostic)
        self.assertEqual(self.session.stats["fallback"], expected.exception.diagnostic.code)
        self.assert_same_generation(prior)
        self.entry.write_text(original)
        self.assertIsNone(module_c.difference(cold, self.compile()))

    def test_nondefault_library_and_multiple_symbols_across_request_kinds(self):
        self.entry.write_text(SCALARS)
        ir = self.session.lower(self.entry)
        self.assertIsNone(self.session.stats["fallback"])
        self.assertIs(self.session.verify_ir(ir), ir)
        self.assertEqual(ir.c_library, "vector_ops")
        self.assertEqual(set(ir.exports), {"adjust_value", "is_positive"})
        emitted = self.session.emit(self.entry)
        self.check_bundle(emitted)
        self.assertIsNone(module_c.difference(emitted, self.compile()))

        ordinary = ModuleEditSession()
        self.addCleanup(ordinary.close)
        fresh = ordinary.emit(self.entry)
        self.assertEqual(ordinary.stats["fallback"], "C interface")
        self.assertIsNone(module_c.difference(emitted, fresh))
        self.assertEqual(ordinary.published(), (None, None, None))

    def test_permissions_and_unsupported_signatures_keep_prior_generation(self):
        self.entry.write_text(SCALARS)
        cold = self.compile()
        prior = self.session.published()

        def check_fallback():
            result = self.session.emit(self.entry)
            self.assertEqual(self.session.stats, {"fallback": "C interface", "checked": 0, "reused": 0})
            self.assert_same_generation(prior)
            self.assertIsNone(module_c.difference(result, module_c.clean(prior[0])))

        # Only the permission table changed. The previous successful check
        # of the same entry must not exempt it from this restriction.
        manifest = self.root / "crank.toml"
        manifest.write_text('[permissions]\nproject = ["extern"]\n')
        check_fallback()
        manifest.unlink()
        for signature in (
            'export extern "C" fn count_bytes(data: []u8) -> usize { return data.len }',
            'export extern "C" fn ignore_value(value: i32) {}',
        ):
            with self.subTest(signature=signature):
                self.entry.write_text(SCALARS + signature + "\n")
                check_fallback()
        self.entry.write_text(SCALARS)
        self.assertIsNone(module_c.difference(cold, self.compile()))
