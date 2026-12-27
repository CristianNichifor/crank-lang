"""A failed or superseded C request cannot change a previous module answer."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import CBackend
from crank_lang.incremental import module_c, program_join
from crank_lang.incremental.module_store import ModuleStore


class ModuleEmissionIsolation(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.entry = Path(folder.name).resolve() / "main.crk"
        self.store = module_c.keep(ModuleStore(self.entry))
        self.edit(1)
        self.first = self.emit()
        self.cache = self.store.keep_lowered.c
        self.snapshot = {key: tuple(row) for key, row in self.cache.digests.items()}
        self.assertTrue(self.snapshot)

    def edit(self, number):
        self.entry.write_text(f"fn main() {{ print({number}) }}\n")
        program_join.check_program(self.store)

    def emit(self):
        result = module_c.emit(self.store)
        self.assertIsNone(module_c.difference(result, module_c.clean(self.store)))
        return result

    def assert_unpublished(self):
        self.assertIs(self.store.keep_lowered.c, self.cache)
        self.assertEqual(self.snapshot, {key: tuple(row) for key, row in self.cache.digests.items()})

    def test_failed_edit_and_verification_leave_lazy_digests_unchanged(self):
        for changed in (False, True):
            with self.subTest(changed=changed):
                if changed:
                    self.edit(2)
                with patch.object(module_c, "clean", side_effect=RuntimeError("oracle interrupted")):
                    with self.assertRaisesRegex(RuntimeError, "oracle interrupted"):
                        module_c.emit(self.store, verified=True)
                self.assert_unpublished()
        self.assertIsNotNone(module_c.difference(self.first, self.emit()))
        self.edit(1)
        self.assertIsNone(module_c.difference(self.first, self.emit()))

    def test_failed_standalone_verification_does_not_install_a_baseline(self):
        with patch.object(module_c, "clean", side_effect=RuntimeError("oracle interrupted")):
            with self.assertRaisesRegex(RuntimeError, "oracle interrupted"):
                module_c.verify(self.store, self.first)
        self.assert_unpublished()
        module_c.verify(self.store, self.first)
        self.assertNotEqual(self.snapshot, self.cache.digests)

    def test_new_check_overtakes_generation_before_next_emission(self):
        self.edit(2)
        second = module_c.clean(self.store)
        generate = CBackend.generate

        def overtaken(backend):
            bundle = generate(backend)
            self.edit(3)
            return bundle

        with patch.object(CBackend, "generate", overtaken):
            old = module_c.emit(self.store)
        self.assertIsNone(module_c.difference(old, second))
        self.assert_unpublished()
        current = self.emit()
        self.assertIsNotNone(module_c.difference(old, current))
        self.assertIsNone(module_c.difference(current, self.emit()))
