"""Publication and fallback boundaries of the module benchmark worker."""
from copy import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.c.emission_fragments import CEmission
from crank_lang.incremental import module_c, program_join
from tools.bench import benchmark_scalability as scaling
from tools.bench.benchmark_semantic_session import compile_fresh_stable
from tools.bench.module_edit import ModuleEditSession


class ModuleEditTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.entry = Path(directory.name) / "main.crk"
        self.entry.write_text("fn main() { print(1) }\n")
        self.session = ModuleEditSession()
        self.addCleanup(self.session.close)

    def test_failed_emission_does_not_publish_an_edit(self):
        original = self.session.emit(self.entry)
        before = self.session.published()
        store, modules, held = before
        digests = {key: tuple(row) for key, row in held.digests.items()}
        previous = modules[self.entry.resolve()]
        self.entry.write_text("fn main() { print(2) }\n")
        emit = module_c.emit

        def interrupted(*args, **kwargs):
            emit(*args, **kwargs)
            raise RuntimeError("interrupted after generating C")

        with patch.object(module_c, "emit", interrupted):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.session.emit(self.entry)
        for old, new in zip(before, self.session.published(), strict=True):
            self.assertIs(old, new)
        self.assertIs(store.modules[self.entry.resolve()], previous)
        self.assertEqual(digests, {key: tuple(row) for key, row in held.digests.items()})
        result = self.session.emit(self.entry)
        self.assertNotEqual(result.source, original.source)
        self.assertIsNone(module_c.difference(result, ModuleEditSession().emit(self.entry)))
        program_join.verify(self.session.published()[0])

    def test_unsupported_join_reports_fresh_fallback_and_preserves_cache(self):
        original = self.session.emit(self.entry)
        store = self.session.published()[0]
        with patch.object(program_join, "lowered_program", return_value=None):
            fallback = self.session.emit(self.entry)
        self.assertIsNone(module_c.difference(original, fallback))
        self.assertEqual(self.session.stats, {"checked": 0, "reused": 0,
                                              "fallback": "unsupported program join"})
        self.assertIs(self.session.published()[0], store)
        self.session.emit(self.entry)
        self.assertEqual(self.session.stats, {"checked": 0, "reused": 1, "fallback": None})
        self.session.close()
        self.assertEqual(self.session.published(), (None, None, None))

    def test_compile_joins_once_and_verifies_lowered_workload_edits(self):
        root = self.entry.parent
        workload = scaling.generate_workload(root, lines=100, modules=3)
        lower_session = ModuleEditSession()
        self.addCleanup(lower_session.close)
        for scenario in scaling.EDIT_SCENARIOS:
            with self.subTest(scenario=scenario):
                scaling.mutate(root, scenario)
                with patch.object(program_join, "lowered_program",
                                  wraps=program_join.lowered_program) as join:
                    result = self.session.compile(workload.source)
                join.assert_called_once()
                self.assertIs(self.session.verify_ir(result.ir), result.ir)
                backend = CBackend(compile_fresh_stable(workload.source))
                source, manifest = backend.generate()
                fresh = CEmission(source, manifest, backend.native_header,
                                  backend.native_modules, backend.native_entry, 0, 0)
                self.assertIsNone(module_c.difference(result, fresh))
                with patch.object(CBackend, "_initialize", side_effect=AssertionError("C setup")):
                    lowered = lower_session.lower(workload.source)
                self.assertIs(lower_session.verify_ir(lowered), lowered)

    def test_owned_ir_does_not_expose_kept_nodes(self):
        original = self.session.compile(self.entry)
        for mode in ("compile", "lower"):
            with self.subTest(mode=mode):
                result = getattr(self.session, mode)(self.entry, owned_ir=True)
                ir = result.ir if mode == "compile" else result
                self.assertEqual(self.session.stats, {"checked": 0, "reused": 1, "fallback": None})
                ir.functions["main"].children.clear()
                ir.functions["main"].token.line = 999
                ir.functions.clear()
                self.session.verify_ir(original.ir)
                again = self.session.compile(self.entry)
                self.session.verify_ir(again.ir)
                self.assertIsNone(module_c.difference(original, again))

    def test_copy_failure_does_not_publish_an_edit(self):
        self.session.lower(self.entry)
        before = self.session.published()
        self.entry.write_text("fn main() { print(2) }\n")
        with patch("tools.bench.module_edit.deepcopy", side_effect=RuntimeError("copy failed")):
            with self.assertRaisesRegex(RuntimeError, "copy failed"):
                self.session.compile(self.entry, owned_ir=True)
        for old, new in zip(before, self.session.published(), strict=True):
            self.assertIs(old, new)
        self.session.verify_ir(self.session.lower(self.entry, owned_ir=True))

    def test_compile_failure_keeps_published_generation(self):
        self.session.compile(self.entry)
        before = self.session.published()
        self.entry.write_text("fn main() { print(2) }\n")
        generate = module_c.Emission.generate

        def interrupted(*args, **kwargs):
            generate(*args, **kwargs)
            raise RuntimeError("interrupted after generating C")

        with patch.object(module_c.Emission, "generate", interrupted):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.session.compile(self.entry)
        for old, new in zip(before, self.session.published(), strict=True):
            self.assertIs(old, new)
        result = self.session.compile(self.entry)
        self.assertIs(self.session.verify_ir(result.ir), result.ir)

    def test_ir_verification_rejects_mismatch_and_fallback(self):
        ir = self.session.lower(self.entry)
        wrong = copy(ir)
        wrong.functions = {}
        with self.assertRaisesRegex(RuntimeError, "not that of a clean build"):
            self.session.verify_ir(wrong)

        store = self.session.published()[0]
        with patch.object(program_join, "lowered_program", return_value=None):
            fallback = self.session.compile(self.entry)
            self.assertEqual(self.session.stats["fallback"], "unsupported program join")
            self.assertIn("main", fallback.ir.functions)
            with self.assertRaisesRegex(RuntimeError, "requires a successful module request"):
                self.session.verify_ir(fallback.ir)
            with patch.object(CBackend, "_initialize", side_effect=AssertionError("C setup")):
                lowered = self.session.lower(self.entry)
            self.assertIn("main", lowered.functions)
        self.assertIs(self.session.published()[0], store)

    def test_only_live_modules_survive_a_mixed_sequence_of_requests(self):
        import gc
        from weakref import ref

        root = self.entry.parent
        workload = scaling.generate_workload(root, lines=100, modules=3)
        seen = []
        for number, scenario in enumerate(scaling.EDIT_SCENARIOS):
            scaling.mutate(root, scenario)
            if number % 2:
                ir = self.session.lower(workload.source)
            else:
                ir = self.session.compile(workload.source).ir
            self.session.verify_ir(ir)
            joined = ref(ir)
            del ir
            gc.collect()
            self.assertIsNone(joined(), scenario)
            for prior, modules in seen:
                self.assertIsNone(prior(), scenario)
                for path, old in modules.items():
                    if old() is not None:
                        self.assertIs(old(), self.session.published()[1][path], scenario)
            store, modules, _ = self.session.published()
            seen.append((ref(store), {path: ref(module) for path, module in modules.items()}))
            del store, modules, _
        self.session.close()
        gc.collect()
        for prior, modules in seen:
            self.assertIsNone(prior())
            self.assertTrue(all(old() is None for old in modules.values()))

    def test_reopening_after_close_starts_cold_and_drops_the_old_entry(self):
        self.session.emit(self.entry)
        self.session.lower(self.entry)
        self.assertEqual(self.session.stats["reused"], 1)
        self.session.close()
        ir = self.session.lower(self.entry)
        self.assertEqual(self.session.stats, {"checked": 1, "reused": 0, "fallback": None})
        self.session.verify_ir(ir)
        other = self.entry.with_name("another.crk")
        other.write_bytes(self.entry.read_bytes())
        result = self.session.compile(other)
        self.session.verify_ir(result.ir)
        self.assertEqual(self.session.stats, {"checked": 1, "reused": 0, "fallback": None})
        self.assertEqual(set(self.session.published()[1]), {other.resolve()})
