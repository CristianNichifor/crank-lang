"""Count source reads at the module boundary without invoking the compiler."""
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from crank_lang.frontend.target_files import asked
from crank_lang.incremental import program_join
from crank_lang.incremental.module_store import WholeProgram
from crank_lang.tooling import build_watch, check_watch


@unittest.skipUnless(sys.platform == "linux", "only hosted Linux uses incremental build watch")
class BuildWatchSources(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.entry = self.root / "main.crk"
        self.dep = self.root / "worker.crk"
        self.entry.write_bytes(b"entry")
        self.dep.write_bytes(b"first\r\n")
        self.args = SimpleNamespace(
            file=self.entry, profile="hosted", memory_limit=None, library_name=None,
            strict_unsafe=False, verify_ir=False, check_items=False, foreign_object=[],
            foreign_bitcode=[], foreign_header=[], link_library=[], borrowed_dispatch=False,
            parallel_file_reads=False, parallel_file_writes=False, parallel_io=False,
            file_read_deadlines=False, no_trap=False)
        self.watch = build_watch.Rounds(None, None, incremental=True)
        self.reads = []

    def lower(self, *, probes=(), failure=None, exports=False, executable=False):
        def read_sources(store):
            # Real module reads, including raw byte digests and newline
            # conversion. The checker and lowerer themselves do no work.
            store.sources, store.texts, store.digests, store.lock_sha256 = {}, {}, {}, None
            store.keep_reached = lambda: None
            for path in probes: asked(path)
            for path in (self.entry, self.dep):
                asked(path)
                store._text(path)
            if failure: raise failure
            return SimpleNamespace(warnings=[])
        read = Path.read_bytes
        def counted(path):
            self.reads.append(path)
            return read(path)
        with (mock.patch.object(Path, "read_bytes", counted),
              mock.patch.object(program_join, "check_program", read_sources),
              mock.patch.object(program_join, "lowered_program", return_value=SimpleNamespace(exports=exports, functions={"main": None} if executable else {}))):
            asked(self.entry)
            self.watch.note_inputs(self.args)
            return self.watch.lowered(self.args, compiler_jobs=1)

    def test_checked_items_receive_current_module_inputs_after_a_docs_only_edit(self):
        self.args.check_items = True
        self.dep.write_bytes(b"/// First")
        with self.watch.files:
            initial = self.lower()
        store = self.watch.store
        self.dep.write_bytes(b"/// Other")
        self.watch.files.forget([str(self.dep)])
        with self.watch.files:
            edited = self.lower()
        self.assertIs(self.watch.store, store)
        self.assertTrue(self.watch.used_incremental)
        self.assertEqual(initial.source_inputs[str(self.dep)], "/// First")
        self.assertEqual(edited.source_inputs[str(self.dep)], "/// Other")
        self.args.verify_ir = True
        with self.watch.files:
            self.assertIsNone(self.lower())
        self.assertFalse(self.watch.used_incremental)

    def test_only_the_store_reads_each_import_before_both_validations(self):
        watch = self.watch
        for data in (b"first\r\n", b"second\r\n", b"first\r\n"):
            self.dep.write_bytes(data)
            watch.files.forget([str(self.dep)])
            with mock.patch.object(check_watch, "content", wraps=check_watch.content) as observed:
                def reads(): return sum(Path(call.args[0]) == self.dep for call in observed.call_args_list)
                with watch.files:
                    ir = self.lower(probes=(self.dep, self.dep))
                    self.assertEqual(ir.source_inputs[str(self.dep)], data.decode().replace("\r\n", "\n"))
                    self.assertEqual(reads(), 0)
                    watch.install([], self.root)
                    self.assertEqual(reads(), 1)
                self.assertFalse(watch.changed_during_round())
                self.assertEqual(reads(), 2)
        self.assertEqual(self.reads, [self.entry, self.dep] * 3)

    def test_capture_changes_with_frozen_stamps_and_reject_late_replacement(self):
        watch = self.watch
        stamp = check_watch.stamp
        with mock.patch.object(check_watch, "stamp", lambda path: stamp(path)[:4]):
            with watch.files: first = self.lower()
            self.dep.write_bytes(b"other\r\n")
            with watch.files:
                next_ir = self.lower()
                self.assertNotEqual(first.source_byte_digests, next_ir.source_byte_digests)
                self.assertFalse(watch.changed_during_round())
                self.dep.write_bytes(b"first\r\n")
                with self.assertRaisesRegex(ValueError, "file changed"):
                    watch.install([], self.root)
            self.assertEqual(set(watch.changed_during_round()), {str(self.dep)})

    def test_entry_exports_require_an_executable(self):
        with self.watch.files:
            self.assertIsNotNone(self.lower(exports=True, executable=True))
        self.assertTrue(self.watch.store.entry_exports)
        self.assertFalse(self.watch.store.scalar_exports)
        self.assertFalse(self.watch.store.explicit_provider)
        self.assertTrue(self.watch.used_incremental)
        with self.watch.files:
            self.assertIsNone(self.lower(exports=True))
        self.assertIsNone(self.watch.store)
        self.assertFalse(self.watch.used_incremental)

    def test_shared_library_keeps_an_export_only_entry_between_edits(self):
        self.args.native_artifact = "shared"
        with self.watch.files:
            self.assertIsNotNone(self.lower(exports=True))
        store = self.watch.store
        self.assertTrue(store.entry_exports)
        self.dep.write_bytes(b"edited")
        self.watch.files.forget([str(self.dep)])
        with self.watch.files:
            edited = self.lower(exports=True)
        self.assertIs(self.watch.store, store)
        self.assertTrue(self.watch.used_incremental)
        self.assertEqual(edited.source_inputs[str(self.dep)], "edited")

    def test_library_name_is_part_of_the_store_identity(self):
        self.args.native_artifact = "shared"
        for name in (None, "atlas", "atlas", "mapkit", None):
            prior = self.watch.store
            self.args.library_name = name
            with self.watch.files:
                self.assertIsNotNone(self.lower(exports=True))
            self.assertEqual(self.watch.store.library_name, name)
            self.assertEqual(self.watch.store is prior, prior is not None and prior.library_name == name)

    def test_changing_provider_policy_replaces_the_store_before_discovery(self):
        for inputs in ([], [str(self.root / "work.o")], []):
            prior = self.watch.store
            self.args.foreign_object = inputs
            with self.watch.files:
                self.assertIsNotNone(self.lower(exports=True, executable=True))
            self.assertIsNot(self.watch.store, prior)
            self.assertTrue(self.watch.store.entry_exports)
            self.assertEqual(self.watch.store.explicit_provider, bool(inputs))

    def test_shared_watch_rechecks_project_defaults_after_each_save(self):
        self.args.native_artifact = "shared"
        with self.watch.files:
            self.assertIsNotNone(self.lower(exports=True))
        for profile, limit in (("bounded", 65536), ("freestanding", None), ("hosted", 65536)):
            self.args.profile, self.args.memory_limit = profile, limit
            with self.subTest(profile=profile), self.watch.files:
                with self.assertRaisesRegex(ValueError, "hosted profile"):
                    self.watch.note_inputs(self.args)
                self.assertFalse(self.watch.used_incremental)
        self.args.profile, self.args.memory_limit = "hosted", None
        with self.watch.files:
            self.assertIsNotNone(self.lower(exports=True))
        self.assertTrue(self.watch.used_incremental)

    def test_fallback_observes_every_input_before_ordinary_compilation(self):
        for failure, exports in ((WholeProgram("import"), False), (OSError("read"), False), (None, True)):
            with self.subTest(failure=failure, exports=exports):
                watch = self.watch
                watch.files.forget([str(self.dep)])
                with watch.files:
                    self.assertIsNone(self.lower(failure=failure, exports=exports))
                    self.assertFalse(watch.used_incremental)
                    self.assertIsNone(watch.files.pending)
                    self.assertEqual(watch.files.held[str(self.dep)][1], check_watch.content(self.dep, check_watch.stamp(self.dep)))
                    self.assertFalse(watch.changed_during_round())
                    self.dep.write_bytes(self.dep.read_bytes() + b"x")
                    self.assertEqual(set(watch.changed_during_round()), {str(self.dep)})

    def test_unselected_and_aliased_candidates_keep_independent_observations(self):
        alternate, absent = self.root / "other.crk", self.root / "missing.crk"
        alternate.write_bytes(b"discarded")
        alias, twin = self.root / "alias.crk", self.root / "twin.crk"
        os.link(self.dep, twin)
        alias.symlink_to(self.dep)
        watch = self.watch
        with watch.files:
            self.lower(probes=(alias, alternate, absent))
            self.assertEqual(watch.files.held[str(alias)][1][1], str(self.dep))
            self.assertFalse(watch.changed_during_round())
            alias.unlink()
            alias.symlink_to(twin)
            alternate.unlink()
            absent.write_bytes(b"found")
            self.assertEqual(set(watch.changed_during_round()), set(map(str, (alias, alternate, absent))))

    def test_import_which_only_exists_during_discovery_cannot_publish(self):
        watch = self.watch
        self.dep.unlink()
        with watch.files:
            asked(self.dep)
            self.dep.write_bytes(b"fleeting")
            self.lower()
            self.dep.unlink()
            with self.assertRaisesRegex(ValueError, "file changed"):
                watch.install([], self.root)
            self.assertEqual(set(watch.changed_during_round()), {str(self.dep)})

    def test_failure_does_not_leave_deferred_reads_enabled(self):
        watch = self.watch
        extra = self.root / "after.crk"
        extra.write_bytes(b"late")
        with watch.files:
            with self.assertRaisesRegex(RuntimeError, "unexpected"):
                self.lower(failure=RuntimeError("unexpected"))
            asked(extra)
            self.assertEqual(watch.files.held[str(extra)][1][0], "file")
            self.assertFalse(watch.changed_during_round())
