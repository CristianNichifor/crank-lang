"""Reentrant publication boundaries of the module edit session."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools.bench import module_edit
from tools.bench.module_edit import ModuleEditSession


class ModuleEditLifetimeTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.outer = root / "outer.crk"
        self.outer.write_text("fn main() { print(1) }\n")
        self.inner = root / "inner.crk"
        self.inner.write_text("fn main() { print(2) }\n")
        self.session = ModuleEditSession()

    def during_modules(self, action, request, *, fallback=False):
        original = self.session._from_modules
        pending = [action]

        def wrapped(*args):
            if pending:
                answer = None if fallback else original(*args)
                pending.pop()()
                return answer
            return original(*args)

        with patch.object(self.session, "_from_modules", wrapped):
            return request()

    def test_owned_result_survives_failure_repair_and_store_release(self):
        import gc
        from weakref import ref

        first = self.session.compile(self.outer, owned_ir=True)
        old_store = ref(self.session.published()[0])
        old_module = ref(self.session.published()[1][self.outer])
        self.outer.write_text("fn main() { print(3) }\n")
        with patch.object(module_edit, "deepcopy", side_effect=RuntimeError("copy failed")):
            with self.assertRaisesRegex(RuntimeError, "copy failed"):
                self.session.lower(self.outer, owned_ir=True)
        self.assertIs(self.session.published()[0], old_store())
        repaired = self.session.compile(self.outer, owned_ir=True)
        self.assertNotEqual(first.source, repaired.source)
        gc.collect()
        self.assertIsNone(old_store())
        self.assertIsNone(old_module())
        self.session.close()
        self.outer.write_text("fn main() { print(1) }\n")
        self.session.lower(self.outer)
        self.assertIs(self.session.verify_ir(first.ir), first.ir)

    def test_close_overtakes_cold_and_warm_requests_and_allows_reopen(self):
        for warm in (False, True):
            with self.subTest(warm=warm):
                if warm:
                    self.session.lower(self.outer)
                result = self.during_modules(
                    self.session.close, lambda: self.session.lower(self.outer)
                )
                self.assertIn("main", result.functions)
                self.assertEqual(self.session.published(), (None, None, None))
                self.assertEqual(self.session.stats, {})
                with self.assertRaisesRegex(RuntimeError, "requires a successful module request"):
                    self.session.verify_ir(result)

        result = self.session.lower(self.outer)
        self.assertEqual(self.session.stats, {"checked": 1, "reused": 0, "fallback": None})
        self.assertIs(self.session.verify_ir(result), result)

    def test_nested_success_owns_publication_even_if_outer_falls_back(self):
        for fallback in (False, True):
            with self.subTest(fallback=fallback):
                self.session.lower(self.inner)
                nested = []
                outer = self.during_modules(
                    lambda: nested.append(self.session.lower(self.inner)),
                    lambda: self.session.lower(self.outer),
                    fallback=fallback,
                )
                self.assertIn("main", outer.functions)
                self.assertEqual(set(self.session.published()[1]), {self.inner})
                self.assertEqual(self.session.stats, {"checked": 0, "reused": 1, "fallback": None})
                self.assertIs(self.session.verify_ir(nested[0]), nested[0])

    def test_close_during_fallback_leaves_stats_cleared(self):
        fresh = module_edit.compile_fresh_stable

        def closing(entry):
            self.session.close()
            return fresh(entry)

        with patch.object(module_edit, "compile_fresh_stable", closing):
            result = self.during_modules(
                lambda: None, lambda: self.session.lower(self.outer), fallback=True
            )
        self.assertIn("main", result.functions)
        self.assertEqual(self.session.published(), (None, None, None))
        self.assertEqual(self.session.stats, {})

    def test_nested_fallback_owns_stats_without_replacing_store(self):
        self.session.lower(self.inner)
        before = self.session.published()

        def run_fallback():
            with patch.object(self.session, "_from_modules", return_value=None):
                self.session.lower(self.inner)

        result = self.during_modules(run_fallback, lambda: self.session.lower(self.outer))
        self.assertIn("main", result.functions)
        for previous, current in zip(before, self.session.published(), strict=True):
            self.assertIs(current, previous)
        self.assertEqual(self.session.stats, {
            "checked": 0, "reused": 0, "fallback": "unsupported program join",
        })
        with self.assertRaisesRegex(RuntimeError, "requires a successful module request"):
            self.session.verify_ir(result)

    def test_failed_nested_request_leaves_outer_eligible_to_publish(self):
        def run_failed():
            with patch.object(self.session, "_from_modules", side_effect=RuntimeError("injected")):
                with self.assertRaisesRegex(RuntimeError, "injected"):
                    self.session.lower(self.inner)

        result = self.during_modules(run_failed, lambda: self.session.lower(self.outer))
        self.assertEqual(set(self.session.published()[1]), {self.outer})
        self.assertEqual(self.session.stats, {"checked": 1, "reused": 0, "fallback": None})
        self.assertIs(self.session.verify_ir(result), result)
