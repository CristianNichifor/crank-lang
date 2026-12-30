"""A linked watch can pass entry-local C value records as values or slices."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Ty, native_only_feature_token
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.incremental import module_c, program_join
from crank_lang.incremental.module_store import ModuleStore, WholeProgram
from crank_lang.ir.ir import ProgramIR
from tests.test_build_watch import Script, ordinary, printed


POINT = 'extern "C" type Point { x: i32, y: i32 }\n'
SOURCE = POINT + '''
extern "C" fn translate(p: Point) -> Point;
extern "C" fn shift_points(points: mut []Point);
extern "C" fn sum_points(points: []Point) -> i32;

fn main() {
    mut points = [2]Point { Point { x: 2, y: 1 }, Point { x: 7, y: 0 } }
    unsafe {
        let p = translate(points[0])
        print(p.x)
        shift_points(mut points)
        print(sum_points(points))
    }
}
'''
PROVIDER = '''
#include <stddef.h>
#include <stdint.h>
struct Point { int32_t x, y; };
struct Point translate(struct Point p) { p.x += p.y; return p; }
void shift_points(struct Point *p, size_t n) {
    for (size_t i = 0; i < n; ++i) p[i] = translate(p[i]);
}
int32_t sum_points(const struct Point *p, size_t n) {
    int32_t sum = 0;
    for (size_t i = 0; i < n; ++i) sum += p[i].x;
    return sum;
}
'''


class RecordImportTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.entry = self.root / "main.crk"
        self.store = module_c.keep(program_join.keep(ModuleStore(self.entry), include_tests=False))
        self.store.entry_exports = self.store.scalar_imports = self.store.slice_imports = True
        self.store.record_imports = self.store.dependency_imports = True

    def discover(self, source, accepted):
        class Discovered(Exception):
            pass

        self.entry.write_text(source)
        with patch.object(self.store, "module", side_effect=Discovered):
            with self.assertRaises(Discovered if accepted else WholeProgram):
                self.store.check_modules()
        if accepted:
            loader = ModuleLoader()
            _, diagnostics = loader.check(loader.discover(self.entry))
            self.assertEqual(diagnostics, [])

    def test_only_complete_local_records_cross_the_boundary(self):
        self.discover(SOURCE, True)
        self.discover(POINT + 'extern "C" type Segment { ends: [2]Point }\n'
                      'extern "C" fn start_point(line: Segment) -> Point;\n', True)
        for source in (POINT + 'extern "C" fn unrelated(x: i32) -> i32;\n',
                       POINT + 'extern "C" allocator heap;\n',
                       SOURCE.replace(POINT, 'extern "C" type Point;\n'),
                       SOURCE.replace("x: i32", "x: Ptr(i32)"),
                       SOURCE.replace("p: Point", "p: mut Point"),
                       SOURCE.replace("p: Point", "p: [2]Point"),
                       SOURCE.replace("-> Point", "-> []Point"),
                       SOURCE.replace(POINT, "")):
            with self.subTest(source=source):
                self.discover(source, False)
        self.entry.with_name("worker.crk").write_text(SOURCE.replace("fn main()", "pub fn work()"))
        self.discover("import worker.{work}\nfn main() { work() }\n", False)
        self.store.record_imports = False
        self.discover(SOURCE, False)

    def test_join_rechecks_layout_ownership_and_original_field_type(self):
        self.entry.write_text(SOURCE)
        loader = ModuleLoader()
        program = loader.discover(self.entry)
        checker, diagnostics = loader.check(program)
        self.assertEqual(diagnostics, [])
        functions = {name: fn for name, fn in checker.functions.items() if fn.attrs.get("foreign")}
        ir = ProgramIR(program=program, source_native_only_token=native_only_feature_token(program),
                       records=checker.records, foreign_functions=functions)
        ir.binding_starts = {}
        ir.source_folder = ir.source_collections = None
        store = self.store
        store.modules_checked = True
        store.imports = loader.imports
        store.keep_lowered.provenance = False
        held = program_join.Kept(ir, 0, False, None, self.entry, store)
        store.modules[self.entry] = SimpleNamespace(kept=held, path=self.entry, reach=(), lowered=ir)
        store.keep_lowered.under[self.entry] = False, None
        record = ir.records["Point"]
        with patch.dict(program_join.COUNTS):
            self.assertIsNotNone(program_join.lowered_program(store))
            with patch.dict(record.attrs, module_id=1):
                self.assertIsNone(program_join.lowered_program(store))
            with patch.dict(record.children[0].attrs, c_type=Ty("Ptr", args=(Ty("i32"),))):
                self.assertIsNone(program_join.lowered_program(store))
            self.assertIsNotNone(program_join.lowered_program(store))

    def test_layout_and_signature_edits_match_clean_lowering_and_emission(self):
        def compare(source):
            self.entry.write_text(source)
            program_join.check_program(self.store)
            program_join.verify(self.store)
            result = module_c.emit(self.store)
            self.assertIsNotNone(result)
            self.assertIsNone(module_c.difference(result, module_c.clean(self.store)))
            self.store.keep_reached()
            return result

        original = compare(SOURCE)
        self.assertIsNone(module_c.difference(original, compare(SOURCE)))
        self.assertFalse(self.store.rechecked)
        compare(SOURCE.replace("y: i32", "y: i64"))
        compare(SOURCE.replace("translate", "move_point"))
        compare(POINT + 'extern "C" type Segment { ends: [2]Point }\n'
                'extern "C" fn start_point(line: Segment) -> Point;\n')
        self.assertIsNone(module_c.difference(original, compare(SOURCE)))

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("clang"), "hosted Linux and Clang")
    def test_linked_edit_rejection_and_repair_match_ordinary_builds(self):
        obj = self.root / "points.o"
        subprocess.run(["clang", "-std=c11", "-fPIC", "-x", "c", "-c", "-", "-o", obj],
                       input=PROVIDER, text=True, check=True, timeout=30)
        out = self.root / "out"
        options = ("--target", "native", "--native-artifact", "exe", "--foreign-object", str(obj))
        watch = Script(self.entry, out, [], *options, incremental=True)

        def save(number, source, expected, valid=True):
            self.entry.write_text(source)
            watch.round(number, {str(self.entry)} if number > 1 else set())
            report = watch.rounds[-1]
            self.assertEqual((report.status, report.incremental), (int(not valid), valid), report.errors)
            self.assertEqual(printed(out), expected)
            if not valid:
                self.assertIn("E210", report.errors)
                return
            fresh = self.root / str(number)
            status, _, errors = ordinary("build", *options, "-o", fresh, self.entry)
            self.assertEqual(status, 0, errors)
            self.assertEqual(printed(fresh), expected)
            for name in ("module.imports.h", "module.c", "module.h", "module.json"):
                self.assertEqual((out / name).read_bytes(), (fresh / name).read_bytes(), name)

        save(1, SOURCE, ["3", "10"])
        store = watch.store
        save(2, SOURCE.replace("x: 2", "x: 5"), ["6", "13"])
        self.assertIs(watch.store, store)
        save(3, SOURCE.replace("p: Point", "p: mut Point"), ["6", "13"], valid=False)
        save(4, SOURCE, ["3", "10"])
