"""Linked watch can reuse modules invoking C through numeric slice arguments."""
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


EXAMPLE = Path(__file__).resolve().parents[1] / "examples/native-c-buffers"
SOURCE = (EXAMPLE / "main.crk").read_text()


class SliceImportTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.entry = self.root / "main.crk"
        self.entry.write_text(SOURCE)
        self.store = module_c.keep(program_join.keep(ModuleStore(self.entry), include_tests=False))
        self.store.entry_exports = self.store.scalar_imports = True
        self.store.slice_imports = self.store.dependency_imports = True

    def test_numeric_slice_admission_does_not_expand_the_rest_of_the_abi(self):
        class Discovered(Exception):
            pass

        for signature, admitted in (
                ("(a: []u8, b: mut []i16, c: []f32, d: bool) -> f64", True),
                ("(a: mut []u64)", True), ("(a: []bool)", False),
                ("(a: mut []bool)", False), ("(a: []Point)", False),
                ("(a: [][]u8)", False), ("(a: mut i32)", False),
                ("(a: []u8) -> []u8", False)):
            self.entry.write_text('extern "C" fn probe' + signature + ';\n')
            with self.subTest(signature=signature), patch.object(self.store, "module", side_effect=Discovered):
                with self.assertRaises(Discovered if admitted else WholeProgram):
                    self.store.check_modules()

    def test_private_slice_imports_and_reversal_match_fresh_ir_and_c(self):
        def compare():
            program_join.check_program(self.store)
            ir = program_join.verify(self.store)
            self.assertEqual([fn.attrs["c_symbol"] for fn in ir.foreign_functions.values()],
                             ["byte_sum", "byte_increment"])
            result = module_c.emit(self.store)
            self.assertIsNotNone(result)
            self.assertIsNone(module_c.difference(result, module_c.clean(self.store)))
            self.store.keep_reached()
            return result

        original = compare()
        self.entry.write_text('import worker.{apply_bytes}\nfn main() { apply_bytes() }\n')
        worker = self.root / "worker.crk"
        worker.write_text(SOURCE.replace("fn main()", "pub fn apply_bytes()"))
        compare()
        worker.write_text(worker.read_text().replace("254, 255", "252, 253"))
        compare()
        self.assertEqual(self.store.rechecked, [str(worker)])
        self.entry.write_text(SOURCE)
        worker.unlink()
        self.assertIsNone(module_c.difference(original, compare()))

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("clang"), "hosted Linux and Clang")
    def test_native_buffers_edits_rejection_and_repair(self):
        obj = self.root / "bytes.o"
        subprocess.run(["clang", "-std=c11", "-fPIC", "-c", EXAMPLE / "bytes.c", "-o", obj],
                       check=True, timeout=30)
        out = self.root / "out"
        options = ("--target", "native", "--native-artifact", "exe", "--foreign-object", str(obj))
        watch = Script(self.entry, out, [], *options, incremental=True)

        def compare(number, expected):
            watch.round(number, {str(self.entry)} if number > 1 else set())
            report = watch.rounds[-1]
            self.assertEqual((report.status, report.incremental), (0, True), report.errors)
            self.assertEqual(printed(out), expected)
            fresh = self.root / str(number)
            status, _, errors = ordinary("build", *options, "-o", fresh, self.entry)
            self.assertEqual(status, 0, errors)
            self.assertEqual(printed(fresh), expected)
            for name in ("module.imports.h", "module.c", "module.h", "module.json"):
                self.assertEqual((out / name).read_bytes(), (fresh / name).read_bytes(), name)

        compare(1, ["510", "258"])
        store = watch.store
        self.entry.write_text(SOURCE.replace("254, 255", "252, 253"))
        compare(2, ["506", "510"])
        self.assertIs(watch.store, store)
        self.entry.write_text(SOURCE.replace("mut []u8", "mut []bool"))
        watch.round(3, {str(self.entry)})
        report = watch.rounds[-1]
        self.assertEqual((report.status, report.incremental), (1, False), report.errors)
        self.assertIn("E210", report.errors)
        self.assertEqual(printed(out), ["506", "510"])
        self.entry.write_text(SOURCE)
        compare(4, ["510", "258"])
