"""Linked watch checks both directions of an entry's C interface together."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.incremental import module_c, program_join
from crank_lang.incremental.module_store import ModuleStore, WholeProgram
from tests.test_build_watch import Script, ordinary, printed


IMPORT = 'extern "C" fn host_delta(value: i32) -> i32;\n'
EXPORT = 'export extern "C" fn delta(value: i32) -> i32 { return value }\n'
MIXED = IMPORT + EXPORT.replace("return value", "unsafe { return host_delta(value) }")
MAIN = 'fn main() { print(delta(40)) }\n'


class MixedWatchTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.entry = self.root / "main.crk"
        self.store = module_c.keep(program_join.keep(ModuleStore(self.entry), include_tests=False))
        self.store.entry_exports = self.store.scalar_imports = True

    def test_import_guard_applies_only_while_an_import_is_present(self):
        class Discovered(Exception):
            pass

        for source, accepted in (
            (MIXED, True), (IMPORT, True), (EXPORT + "// Ptr\n", True), (MIXED + "// Ptr\n", True),
            (EXPORT + "fn raw(p: Ptr(i32)) {}\n", True),
            (MIXED + "fn raw(p: Ptr(i32)) {}\n", False),
            (IMPORT + 'extern "C" type Point { x: i32 }\n', False),
            (EXPORT + 'extern "C" fn notify(data: []u8);\n', False),
            (EXPORT + 'extern "C" allocator heap;\n', False),
        ):
            self.entry.write_text(source)
            with self.subTest(source=source), patch.object(self.store, "module", side_effect=Discovered):
                with self.assertRaises(Discovered if accepted else WholeProgram):
                    self.store.check_modules()

    def test_interface_transitions_match_clean_ir_and_c(self):
        record = ('extern "C" type Point { x: i32 }\n'
                  'export extern "C" fn project(p: Point) -> i32 { return delta(p.x) }\n')
        for source in (EXPORT, MIXED, MIXED, record + MIXED, IMPORT, MIXED + MAIN, EXPORT, MIXED):
            with self.subTest(source=source):
                self.entry.write_text(source)
                program_join.check_program(self.store)
                ir = program_join.verify(self.store)
                self.assertEqual(list(ir.foreign_functions), ["host_delta"] if IMPORT in source else [])
                self.assertEqual(ir.source_native_only_token is not None, IMPORT in source)
                self.assertEqual(ir.c_library, "main" if "export" in source else "module")
                bundle = module_c.emit(self.store)
                self.assertIsNotNone(bundle)
                self.assertIsNone(module_c.difference(bundle, module_c.clean(self.store)))
                self.store.keep_reached()

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("clang"), "hosted Linux with Clang")
    def test_relinked_provider_reuses_modules_in_both_artifacts(self):
        obj = self.root / "delta.o"
        for artifact in ("exe", "shared"):
            out, fresh = self.root / artifact, self.root / ("fresh-" + artifact)
            options = ("--target", "native", "--native-artifact", artifact, "--foreign-object", str(obj))
            watch = Script(self.entry, out, [], "--watch-compiler", "incremental", *options, incremental=True)
            self.entry.write_text(MIXED + (MAIN if artifact == "exe" else ""))
            for turn in (1, 2):
                subprocess.run(["clang", "-fPIC", "-x", "c", "-c", "-", "-o", obj],
                               input=f"int host_delta(int x) {{ return x + {turn}; }}\n",
                               text=True, check=True, timeout=30)
                watch.round(turn, {str(obj)} if turn == 2 else set())
                report = watch.rounds[-1]
                self.assertEqual((report.status, report.incremental), (0, True), report.errors)
                if turn == 1:
                    store = watch.store
                else:
                    self.assertIs(watch.store, store)
                    self.assertFalse(store.rechecked)
                if artifact == "exe":
                    self.assertEqual(printed(out), [str(40 + turn)])
                else:
                    # A separate loader must see the newly linked image.
                    code = "import ctypes, sys; print(ctypes.CDLL(sys.argv[1]).delta(40))"
                    self.assertEqual(subprocess.check_output([sys.executable, "-I", "-c", code, out / "module.so"],
                                                             text=True, timeout=30), f"{40 + turn}\n")
            status, _, errors = ordinary("build", *options, "-o", fresh, self.entry)
            self.assertEqual(status, 0, errors)
            for name in ("module.imports.h", "module.h", "module.hpp", "module.json", "module.c"):
                self.assertEqual((out / name).read_bytes(), (fresh / name).read_bytes(), name)
