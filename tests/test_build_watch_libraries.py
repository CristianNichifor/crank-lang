"""Watching advertised driver paths must never change which library the driver selects."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from crank_lang.backends.c import native_build
from crank_lang.frontend.frontend import Fault
from crank_lang.tooling.build_watch import Rounds


class SDKWatchTests(unittest.TestCase):
    def test_missing_sdk_stub_wakes_the_watch_on_installation(self):
        watch = Rounds(None, None)
        with (tempfile.TemporaryDirectory() as root,
              mock.patch.object(native_build, "host_target", return_value=native_build.MACHO),
              mock.patch.object(native_build, "macos_sdk", return_value=Path(root)),
              mock.patch.object(native_build, "run") as query):
            stub = Path(root) / "usr/lib/libSystem.tbd"
            with watch.files, self.assertRaisesRegex(ValueError, "missing macOS SDK stub"):
                native_build.link_library_inputs(["c"], "clang", watch.library_paths)
            stub.parent.mkdir(parents=True)
            stub.write_bytes(b"stub")
            self.assertEqual(set(watch.files.changed()), {str(stub)})
            with watch.files:
                record, = native_build.link_library_inputs(["c"], "clang", watch.library_paths)
            self.assertEqual(record["path"], str(stub))
            query.assert_not_called()


@unittest.skipUnless(sys.platform == "linux", "Linux driver search")
class LibraryWatchTests(unittest.TestCase):
    def setUp(self):
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        root = Path(held.name).resolve()
        self.early, self.late = root / "first path", root / "last"
        self.late.mkdir()
        self.watch = Rounds(None, None)
        self.queries = []
        self.search = f"programs: =/unused\nlibraries: ={self.early}:{self.late}\n"
        driver = mock.patch.object(native_build, "run", self.driver)
        driver.start()
        self.addCleanup(driver.stop)

    def driver(self, command, **options):
        option = command[-1]
        self.queries.append(option)
        if option == "-print-search-dirs":
            if self.search is None: raise subprocess.TimeoutExpired(command, 5)
            return SimpleNamespace(stdout=self.search)
        filename = option.removeprefix("-print-file-name=")
        for folder in (self.early, self.late):
            path = folder / filename
            if path.exists(): return SimpleNamespace(stdout=str(path))
        return SimpleNamespace(stdout=filename)

    def resolve(self, names=("fixture",), manifests=()):
        with self.watch.files:
            return native_build.system_libraries("clang", names, manifests, self.watch.library_paths)

    def test_first_missing_library_then_archive_then_earlier_shared_library(self):
        with self.assertRaisesRegex(ValueError, "the linker finds no"):
            self.resolve()
        self.assertEqual(self.queries.count("-print-search-dirs"), 1)
        calls = len(self.queries)
        for _ in range(5): self.assertFalse(self.watch.files.changed(read=True))
        self.assertEqual(len(self.queries), calls)
        archive = self.late / "libfixture.a"
        archive.write_bytes(b"archive")
        self.assertEqual(set(self.watch.files.changed()), {str(archive)})
        self.assertEqual(self.resolve()[0]["path"], str(archive))
        shared = self.late / "libfixture.so"
        shared.write_bytes(b"shared")
        self.assertEqual(set(self.watch.files.changed()), {str(shared)})
        self.assertEqual(self.resolve()[0]["path"], str(shared))
        self.early.mkdir()
        first = self.early / shared.name
        first.write_bytes(b"other")
        self.assertEqual(set(self.watch.changed_during_round()), {str(first)})
        selected = self.resolve()
        self.assertEqual(selected[0]["path"], str(first))
        self.assertEqual(selected, native_build.system_libraries("clang", ("fixture",), ()))
        self.assertEqual(self.queries.count("-print-search-dirs"), 4)

    def test_manifest_lookup_recovers_without_a_previous_selection(self):
        item = SimpleNamespace(name="c", soname=[], version="1", license="test")
        library = SimpleNamespace(name="project", inputs=SimpleNamespace(systems=[item]), token=None)
        with self.assertRaises(Fault) as failed: self.resolve((), (library,))
        self.assertEqual(failed.exception.diagnostic.code, "E824")
        path = self.late / "libc.so"
        path.write_bytes(b"stub")
        self.assertEqual(set(self.watch.files.changed()), {str(path)})
        self.assertEqual(self.resolve((), (library,))[0]["path"], str(path))

    def test_unavailable_search_hints_leave_the_driver_in_charge(self):
        self.assertEqual(self.resolve(()), [])
        self.assertFalse(self.queries)
        library = self.late / "libfixture.so"
        library.write_bytes(b"library")
        for self.search in (None, "no search listing", "libraries: =relative"):
            self.assertEqual(self.resolve()[0]["path"], str(library))
            self.assertEqual(set(self.watch.files.held), {str(library)})

    def test_probe_count_is_bounded_even_for_long_lists(self):
        self.search = "libraries: =" + os.pathsep.join(str(self.late / str(i)) for i in range(1000))
        with self.assertRaises(ValueError): self.resolve()
        self.assertEqual(len(self.watch.files.held), 128)  # 64 each for .so and .a
