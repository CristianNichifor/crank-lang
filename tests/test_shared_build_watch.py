"""Incremental Linux shared builds must leave a usable library after each save."""
import os
import shutil
import sys
import unittest
from unittest import mock

import crank
from crank_lang.backends.c import backend
from crank_lang.backends.c.native_build import digest_file
from crank_lang.incremental.module_store import ModuleStore, WholeProgram
from crank_lang.tooling import build_watch
from tests import test_native_shared_parity as parity
from tests.test_build_watch import Script
from tests.test_c_exports import CLANG, CExportTestCase


SHARED = ("--target", "native", "--native-artifact", "shared", "--build-facts")
INCREMENTAL = ("--watch-compiler", "incremental", *SHARED)


@unittest.skipUnless(sys.platform == "linux", "only Linux supports incremental shared watch")
class SharedWatchCommand(unittest.TestCase):
    def test_named_trap_collision_is_detected_before_lowering(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as root:
            entry = Path(root) / "main.crk"
            entry.write_text('export extern "C" fn atlas_on_trap() {}\n')
            store = ModuleStore(entry)
            store.library_name = "atlas"
            store.entry_exports = True
            with mock.patch("crank_lang.incremental.module_unit._lower_owned_fresh", side_effect=AssertionError):
                with self.assertRaisesRegex(WholeProgram, "E325"):
                    store.check_modules()

    def test_explicit_incremental_shared_watch_reaches_the_watcher(self):
        with mock.patch.object(build_watch, "watch", return_value=0) as start:
            words = ["build", "--watch", *INCREMENTAL, "main.crk"]
            self.assertEqual(crank.main(words), 0)
            start.assert_called_once_with(crank.main, words, incremental=True)


@unittest.skipUnless(sys.platform == "linux" and CLANG and shutil.which("nm"), "Linux, Clang and nm required")
class SharedWatchTests(CExportTestCase):
    # Use the same CLI oracle, C and Python clients, symbol and receipt checks
    # as the ordinary shared publication tests. Only the producer differs.
    library_build = parity.NativeSharedParityTests.library_build
    clients = parity.NativeSharedParityTests.clients
    observe = parity.NativeSharedParityTests.observe

    def test_named_library_rejects_trap_collision_and_recovers(self):
        original = ('error Status { Empty }\n'
                    'export extern "C" fn pick(value: i32) -> Status!i32 {\n'
                    '    if value == 0 { fail Status.Empty }\n'
                    '    return value + 1\n'
                    '}\n')
        entry = self.source(original)
        options = ("--library-name", "atlas")
        watch = Script(entry, self.out, [], *INCREMENTAL, *options, incremental=True)

        def save(number, text, valid=True):
            entry.write_text(text)
            watch.round(number, {str(entry)} if number > 1 else set())
            report = watch.rounds[-1]
            self.assertEqual((report.status, report.incremental), (int(not valid), valid), report.errors)
            if not valid:
                self.assertIn("E325", report.errors)
                self.assertIn("atlas_on_trap", report.errors)
                return
            header = (self.out / "module.h").read_text()
            self.assertIn("atlas_on_trap", header)
            self.assertIn("atlas_Status_message", header)
            self.assertNotIn("main_on_trap", header)

        save(1, original)
        store = watch.store
        edited = original.replace("+ 1", "+ 2")
        save(2, edited)
        self.assertIs(watch.store, store)
        program = digest_file(self.out / "module.so")
        save(3, edited.replace("fn pick", "fn atlas_on_trap"), valid=False)
        self.assertEqual(digest_file(self.out / "module.so"), program)
        save(4, original)
        clean = self.root / "clean"
        self.library_build(clean, *options)
        for name in ("module.c", "module.h", "module.json"):
            self.assertEqual((self.out / name).read_bytes(), (clean / name).read_bytes(), name)

    def test_dependency_edit_failed_save_rename_and_removal(self):
        original = ('import worker.{apply_delta}\n'
                    'export extern "C" fn scalar_adjust(value: i32) -> i32 { return apply_delta(value) }\n')
        entry = self.source(original)
        worker = self.source("pub fn apply_delta(value: i32) -> i32 { return value + 1 }\n", "worker.crk")
        watch = Script(entry, self.out, [], *INCREMENTAL, incremental=True)

        def save(number, path=None, *, error=None, incremental=True):
            changed = set(watch.files.changed(read=True)) if path else set()
            if path:
                self.assertIn(str(path), changed)
            watch.round(number, changed)
            report = watch.rounds[-1]
            self.assertEqual((report.status, report.incremental), (int(error is not None), incremental), report.errors)
            if error is not None:
                self.assertIn(error, report.errors)
            else:
                self.assertIn(str(self.out / "module.so"), report.output.splitlines())

        def compare(stage, symbol, expected):
            clean = self.root / stage
            self.library_build(clean)
            self.assertEqual(self.observe(self.out, symbol, expected), self.observe(clean, symbol, expected))
            self.assertEqual((self.out / "module.c").read_bytes(), (clean / "module.c").read_bytes())

        save(1)
        compare("initial", "scalar_adjust", 41)
        store = watch.store
        stamp = worker.stat()
        worker.write_text(worker.read_text().replace("+ 1", "+ 2"))
        os.utime(worker, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        save(2, worker)
        self.assertIs(watch.store, store)
        self.assertIn(str(worker), store.rechecked)
        compare("body", "scalar_adjust", 42)

        def publication():
            return {path.name: digest_file(path) for path in self.out.iterdir() if path.is_file()}

        before = publication()
        renamed = original.replace("scalar_adjust", "scalar_offset")
        entry.write_text(renamed.replace("apply_delta(value)", "missing"))
        save(3, entry, error="E101", incremental=False)
        self.assertEqual(publication(), before)
        self.clients(self.out, "scalar_adjust", 42)

        # Even a late failure after the new library has linked must leave
        # the previous image, headers, bindings and receipt together.
        entry.write_text(renamed)
        with mock.patch.object(backend, "_with_build_facts", side_effect=ValueError("receipt failed")) as facts:
            save(4, entry, error="receipt failed")
            facts.assert_called_once()
        self.assertEqual(publication(), before)
        self.clients(self.out, "scalar_adjust", 42)

        entry.write_text(renamed + "\n")
        save(5, entry)
        compare("repaired", "scalar_offset", 42)
        store = watch.store
        entry.write_text(original)
        save(6, entry)
        self.assertIs(watch.store, store)
        self.assertNotIn(str(worker), store.rechecked)
        compare("restored", "scalar_adjust", 42)

        # A main function in a shared build must not turn it into an
        # executable. Dropping the last C export removes its bindings.
        entry.write_text("fn main() {}\n")
        save(7, entry)
        clean = self.root / "no_exports"
        self.library_build(clean)
        for name in ("module.hpp", "module_ctypes.py", "program"):
            self.assertFalse((self.out / name).exists(), name)
        for name in ("module.h", "module.json", "module.c"):
            self.assertEqual((self.out / name).read_bytes(), (clean / name).read_bytes(), name)
