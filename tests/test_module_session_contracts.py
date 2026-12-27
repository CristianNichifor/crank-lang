"""Replacement contracts for a persistent hosted module store."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.incremental import module_c, program_join
from crank_lang.incremental.module_schedule import ScheduledStore
from crank_lang.incremental.module_store import ModuleStore

LIB = "pub fn value() -> i32 { return 7 }\n"
MAIN = "import lib.{value}\nfn main() { print(value()) }\n"


class ModuleSessionContracts(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.entry = Path(folder.name).resolve() / "main.crk"
        self.lib = self.entry.with_name("lib.crk")
        self.lib.write_text(LIB)
        self.entry.write_text(MAIN)
        self.store = module_c.keep(ModuleStore(self.entry))

    def check(self):
        checked = program_join.check_program(self.store)
        self.assertEqual(checked.diagnostics, [])
        self.store.keep_reached()
        return checked

    def emit(self):
        result = module_c.emit(self.store)
        self.assertIsNotNone(result)
        self.assertIsNone(module_c.difference(result, module_c.clean(self.store)))
        return result

    def test_failed_emission_leaves_the_previous_cache_and_retries_the_edit(self):
        self.check()
        original = self.emit()
        held = self.store.keep_lowered.c
        original_fragments = dict(held.fragments)
        original_names = dict(held.names)
        original_digests = dict(held.digests)

        self.lib.write_text(LIB.replace("return 7", "return 9"))
        self.assertEqual(self.check().modules, [str(self.lib)])
        clean = module_c.clean(self.store)
        self.assertIsNotNone(module_c.difference(original, clean))
        failed = RuntimeError("injected failure after bundle generation")

        def fail(store, result, *_):
            self.assertIs(store, self.store)
            self.assertIsNone(module_c.difference(result, clean))
            raise failed

        with patch.object(module_c, "verify", side_effect=fail) as verify:
            with self.assertRaises(RuntimeError) as raised:
                module_c.emit(self.store, verified=True)
            self.assertIs(raised.exception, failed)
            verify.assert_called_once()

        self.assertIs(self.store.keep_lowered.c, held)
        self.assertEqual(held.fragments, original_fragments)
        self.assertEqual(held.names, original_names)
        self.assertEqual(held.digests, original_digests)
        self.assertEqual(self.check().modules, [])
        retried = self.emit()
        self.assertIsNot(self.store.keep_lowered.c, held)
        self.assertGreater(retried.eligible_bodies_emitted, 0)
        self.assertEqual(self.emit().eligible_bodies_emitted, 0)

    def test_removed_import_evicts_its_module_and_emission_records(self):
        self.check()
        original = self.emit()
        original_cache = self.store.keep_lowered.c
        value_keys = {key for key in original_cache.fragments if key[0].rpartition("__")[2] == "value"}
        self.assertTrue(value_keys)
        self.assertLessEqual(value_keys, original_cache.names.keys())
        self.assertIn(self.lib, self.store.modules)
        old_number = self.store.numbers[self.lib]
        lib_functions = self.store.modules[self.lib].kept.ir.functions
        old_ids = {id(function) for function in lib_functions.values()}
        self.assertFalse(old_ids.isdisjoint(original_cache.digests))

        self.entry.write_text("fn main() { print(1) }\n")
        self.check()
        self.assertEqual(set(self.store.modules), {self.entry})
        self.assertEqual(set(self.store.held), {self.entry})
        self.assertEqual(self.store.numbers[self.lib], old_number)
        self.emit()
        cache = self.store.keep_lowered.c
        self.assertTrue(value_keys.isdisjoint(cache.fragments))
        self.assertTrue(value_keys.isdisjoint(cache.names))
        self.assertTrue(old_ids.isdisjoint(cache.digests))

        self.entry.write_text(MAIN)
        self.assertIn(str(self.lib), self.check().modules)
        repaired = self.emit()
        self.assertEqual(self.store.numbers[self.lib], old_number)
        self.assertIsNone(module_c.difference(repaired, original))
        self.assertIn("value", {name.rpartition("__")[2] for _, name in self.store.keep_lowered.c.emitted})

    def test_scheduled_c_recovers_after_removing_a_transitive_source(self):
        leaf = self.entry.with_name("leaf.crk")
        source = "pub fn number() -> i32 { return 7 }\n"
        middle = "import leaf.{number}\npub fn value() -> i32 { return number() }\n"
        leaf.write_text(source)
        self.lib.write_text(middle)
        self.store = module_c.keep(ScheduledStore(self.entry))
        self.check()
        original = self.emit()

        self.lib.write_text(LIB.replace("return 7", "return 9"))
        leaf.unlink()
        self.assertEqual(self.check().modules, [str(self.lib), str(self.entry)])
        self.assertEqual(self.store.unscheduled, [])
        self.assertNotIn(leaf, self.store.modules)
        self.assertNotIn(leaf, self.store.held)
        program_join.verify(self.store)
        edited = self.emit()
        self.assertNotIn(str(leaf), edited.native_modules)
        self.assertIsNotNone(module_c.difference(edited, original))
        self.assertEqual(self.check().modules, [])

        leaf.write_text(source)
        self.lib.write_text(middle)
        self.check()
        program_join.verify(self.store)
        self.assertIsNone(module_c.difference(self.emit(), original))

    def test_mutating_a_returned_bundle_leaves_the_next_emission_intact(self):
        self.check()
        first = self.emit()
        self.assertTrue(first.manifest)
        self.assertTrue(first.native_modules)
        first.manifest.clear()
        first.native_modules.clear()

        self.assertEqual(self.check().modules, [])
        second = self.emit()
        self.assertGreater(second.body_hits, 0)
        self.assertEqual(second.eligible_bodies_emitted, 0)


if __name__ == "__main__":
    unittest.main()
