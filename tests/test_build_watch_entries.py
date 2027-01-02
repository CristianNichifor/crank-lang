"""Switch the project entry between incremental rounds. Only emit C in memory."""
import gc
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import weakref

from crank_lang.incremental import module_c, program_join
from crank_lang.tooling.build_watch import Rounds
from crank_lang.tooling.project_entry import project_entry


@unittest.skipUnless(sys.platform == "linux", "only hosted Linux uses incremental build watch")
class AlternatingEntries(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(module_c.FORGET.clear)
        self.enterContext(patch.dict(program_join.COUNTS))
        self.root = Path(directory.name).resolve()
        self.config = self.root / "crank.toml"
        self.lib = self.root / "lib.crk"
        self.library = "pub fn answer(x: i32) -> i32 { return x + 1 }\n"
        self.lib.write_text(self.library)
        for i, name in enumerate(("left", "right", "third")):
            (self.root / f"{name}.crk").write_text(
                f"import lib.{{answer}}\nfn main() {{ print(answer({i})) }}\n")
        self.watch = Rounds(None, None, incremental=True)
        self.args = SimpleNamespace(
            profile="hosted", memory_limit=None, library_name=None,
            strict_unsafe=False, verify_ir=False, foreign_object=[], foreign_bitcode=[],
            foreign_header=[], link_library=[], borrowed_dispatch=False,
            parallel_file_reads=False, parallel_file_writes=False, parallel_io=False,
            file_read_deadlines=False, no_trap=False)

    def switch(self, name, *, fallback=False):
        self.config.write_text(f'[build]\nentry = "{name}.crk"\n')
        with self.watch.files:
            self.args.file = project_entry(self.root)
            self.watch.note_inputs(self.args)
            joined = self.watch.lowered(self.args, compiler_jobs=1)
        self.assertIn(str(self.config), self.watch.files.manifests)
        self.assertFalse(self.watch.changed_during_round())
        store = self.watch.store
        if fallback:
            self.assertIsNone(joined)
            self.assertIsNone(store)
            self.assertFalse(self.watch.used_incremental)
            return
        self.assertIsNotNone(joined)
        self.assertEqual(store.entry, self.root / f"{name}.crk")
        self.assertTrue(self.watch.used_incremental)
        self.assertEqual(joined.source_inputs[str(self.lib)], self.lib.read_text())
        result = module_c.emit(store, verified=True)
        self.assertIsNotNone(result)
        self.assertIsNone(module_c.difference(result, module_c.clean(store)))
        return store, result

    def test_return_to_entry_reuses_checked_modules_and_emitted_bodies(self):
        left, original = self.switch("left")
        right, _ = self.switch("right")
        self.assertNotIn(str(left.entry), self.watch.files.held)
        restored, repeated = self.switch("left")
        self.assertIs(restored, left)
        self.assertNotIn(str(right.entry), self.watch.files.held)
        self.assertEqual(left.rechecked, [])
        self.assertGreater(repeated.body_hits, 0)
        self.assertIsNone(module_c.difference(original, repeated))
        self.lib.write_text(self.library.replace("+ 1", "+ 2"))
        for name, old in (("right", right), ("left", left)):
            current, _ = self.switch(name)
            self.assertIs(current, old)
            self.assertEqual(current.rechecked, [str(self.lib)])
        self.lib.write_text(self.library)
        self.switch("right")
        _, reversed_edit = self.switch("left")
        self.assertIsNone(module_c.difference(original, reversed_edit))

    def test_third_entry_evicts_the_least_recently_used_store(self):
        left, _ = self.switch("left")
        evicted = weakref.ref(self.switch("right")[0])
        self.assertIs(self.switch("left")[0], left)
        gc.collect()
        self.assertIsNotNone(evicted())
        self.switch("third")
        gc.collect()
        self.assertIsNone(evicted())
        self.assertIs(self.switch("left")[0], left)
        self.assertTrue(self.switch("right")[0].rechecked)

    def test_ending_a_watch_releases_both_stores(self):
        stores = [weakref.ref(self.switch(name)[0]) for name in ("left", "right")]
        del self.watch
        gc.collect()
        self.assertTrue(all(store() is None for store in stores))

    def test_returning_to_a_broken_entry_forgets_only_its_store(self):
        left, _ = self.switch("left")
        right, _ = self.switch("right")
        original = left.entry.read_text()
        left.entry.write_text(original.replace("answer(0)", "answer(true)"))
        self.switch("left", fallback=True)
        left.entry.write_text(original)
        self.assertIsNot(self.switch("left")[0], left)
        self.assertIs(self.switch("right")[0], right)

    def test_provider_policy_is_checked_on_return_to_each_entry(self):
        left, _ = self.switch("left")
        right, _ = self.switch("right")
        self.args.foreign_object = [str(self.root / "provider.o")]
        changed, _ = self.switch("left")
        self.assertIsNot(changed, left)
        self.assertTrue(changed.explicit_provider)
        self.args.foreign_object = []
        self.assertIs(self.switch("right")[0], right)
        restored, _ = self.switch("left")
        self.assertIsNot(restored, left)
        self.assertIsNot(restored, changed)

    def test_recheck_eligibility_when_reactivating_and_clear_on_unsupported_options(self):
        left, _ = self.switch("left")
        self.switch("right")
        with patch.object(left, "crowded", return_value=True):
            current, _ = self.switch("left")
            self.assertIsNot(current, left)
        right, _ = self.switch("right")
        self.args.verify_ir = True
        self.switch("left", fallback=True)
        self.args.verify_ir = False
        self.assertIsNot(self.switch("left")[0], current)
        self.assertIsNot(self.switch("right")[0], right)
