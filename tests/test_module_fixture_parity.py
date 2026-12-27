"""Module and whole-program parity on the existing session fixtures."""
from pathlib import Path
import shutil
import tempfile
import unittest

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.c.emission_fragments import CEmission
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.frontend.frontend import Fault
from crank_lang.incremental import module_c
from tools.bench.benchmark_semantic_session import compile_fresh_stable
from tools.bench.module_edit import ModuleEditSession


FIXTURES = Path(__file__).parent / "fixtures"


class ModuleFixtureParityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.project = Path(directory.name) / "project"
        self.entry = self.project / "main.crk"
        self.session = ModuleEditSession()
        self.addCleanup(self.session.close)

    def assert_fresh_bundle(self, result):
        ir = compile_fresh_stable(self.entry)
        backend = CBackend(ir)
        source, manifest = backend.generate()
        expected = CEmission(source, manifest, backend.native_header,
                             backend.native_modules, backend.native_entry, 0, 0)
        self.assertIsNone(module_c.difference(result, expected))
        return ir

    def test_connected_edits_and_reversion_match_fresh_c_and_wasm(self):
        shutil.copytree(FIXTURES / "session_connected", self.project)
        original = self.entry.read_text()
        edited = original.replace("return n + 1", "return n / 1")
        self.assertNotEqual(original, edited)
        for scenario, source in (("cold", original), ("warm", original),
                                 ("edit", edited), ("revert", original)):
            with self.subTest(scenario=scenario):
                self.entry.write_text(source)
                result = self.session.compile(self.entry)
                self.assertIsNone(self.session.stats["fallback"])
                self.assertIs(self.session.verify_ir(result.ir), result.ir)
                fresh = self.assert_fresh_bundle(result)
                wasm = DirectWasmBackend(result.ir).generate()
                self.assertEqual(wasm, DirectWasmBackend(fresh).generate())
                if scenario == "cold":
                    cold_result, cold_wasm = result, wasm
                elif scenario == "edit":
                    self.assertGreater(self.session.stats["checked"], 0)
                    self.assertNotEqual(result.source, cold_result.source)
                    self.assertNotEqual(wasm, cold_wasm)
                else:
                    self.assertIsNone(module_c.difference(result, cold_result))
                    self.assertEqual(wasm, cold_wasm)
                if scenario != "cold":
                    self.assertGreater(self.session.stats["reused"], 0)
                if scenario == "warm":
                    self.assertEqual(self.session.stats["checked"], 0)

    def test_aggregate_c_interface_falls_back_and_recovers(self):
        shutil.copytree(FIXTURES / "session_aggregates", self.project)
        with_export = self.entry.read_text()
        without_export = with_export.replace('export extern "C" fn scalar_adjust',
                                             "fn scalar_adjust")
        self.assertNotEqual(with_export, without_export)
        self.entry.write_text(without_export)
        before = self.session.compile(self.entry)
        self.assertIsNone(self.session.stats["fallback"])
        self.assertIs(self.session.verify_ir(before.ir), before.ir)
        self.assert_fresh_bundle(before)
        published = self.session.published()

        self.entry.write_text(with_export)
        fallback = self.session.compile(self.entry)
        self.assertEqual(self.session.stats, {"fallback": "C interface", "checked": 0, "reused": 0})
        self.assert_fresh_bundle(fallback)
        self.assertNotEqual(fallback.source, before.source)
        with self.assertRaisesRegex(RuntimeError, "requires a successful module request"):
            self.session.verify_ir(fallback.ir)

        worker = self.project / "worker.crk"
        valid_worker = worker.read_text()
        invalid_worker = valid_worker.replace("identity(i32, seed + 2)", 'identity(i32, "invalid")')
        self.assertNotEqual(valid_worker, invalid_worker)
        worker.write_text(invalid_worker)
        with self.assertRaises(Fault) as actual:
            self.session.compile(self.entry)
        with self.assertRaises(Fault) as expected:
            compile_fresh_stable(self.entry)
        actual_diag = actual.exception.diagnostic
        expected_diag = expected.exception.diagnostic
        self.assertEqual(actual_diag, expected_diag)
        self.assertEqual(self.session.stats["fallback"], "C interface")

        worker.write_text(valid_worker)
        repaired = self.session.compile(self.entry)
        self.assertEqual(self.session.stats, {"fallback": "C interface", "checked": 0, "reused": 0})
        self.assert_fresh_bundle(repaired)
        self.assertIsNone(module_c.difference(repaired, fallback))
        for previous, current in zip(published, self.session.published(), strict=True):
            self.assertIs(current, previous)

        self.entry.write_text(without_export)
        recovered = self.session.compile(self.entry)
        self.assertIsNone(self.session.stats["fallback"])
        self.assertGreater(self.session.stats["reused"], 0)
        self.assertIs(self.session.verify_ir(recovered.ir), recovered.ir)
        self.assert_fresh_bundle(recovered)
        self.assertIsNone(module_c.difference(recovered, before))

    def test_imported_sort_tracks_the_callers_closure_and_repair(self):
        shutil.copytree(FIXTURES.parents[1] / "applications" / "kv", self.project)
        store = self.project / "store.crk"
        original = store.read_text()
        comparison = "precedes(names[a.start..a.end], names[b.start..b.end])"
        self.assertEqual(original.count(comparison), 1)
        reverse = original.replace(comparison, "precedes(names[b.start..b.end], names[a.start..a.end])")
        invalid = reverse.replace("fn [ref names](a, b)", "fn [ref missing](a, b)")
        self.assertNotEqual(invalid, reverse)
        before = self.session.compile(self.entry)
        self.session.verify_ir(before.ir)
        store.write_text(reverse)
        changed = self.session.compile(self.entry)
        self.assertEqual(self.session.stats["checked"], 1)
        self.assertGreater(self.session.stats["reused"], 0)
        self.session.verify_ir(changed.ir)
        self.assert_fresh_bundle(changed)
        self.assertNotEqual(before.source, changed.source)
        store.write_text(invalid)
        with self.assertRaises(Fault) as actual:
            self.session.compile(self.entry)
        with self.assertRaises(Fault) as expected:
            compile_fresh_stable(self.entry)
        self.assertEqual(actual.exception.diagnostic.code, "E235")
        self.assertEqual(actual.exception.diagnostic, expected.exception.diagnostic)
        store.write_text(original)
        restored = self.session.compile(self.entry)
        self.session.verify_ir(restored.ir)
        self.assertIsNone(module_c.difference(restored, before))


if __name__ == "__main__":
    unittest.main()
