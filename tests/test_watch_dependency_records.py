"""A linked watch keeps the private C value layouts of dependencies in their modules."""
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


POINT = 'extern "C" type Point { x: i32, y: i32 }\n'
LEFT = POINT + '''extern "C" fn host_left(p: Point) -> Point;
extern "C" fn total_left(points: []Point) -> i32;

pub fn left(x: i32) -> i32 {
    let points = [2]Point { Point { x: x, y: 1 }, Point { x: 7, y: 0 } }
    unsafe {
        let p = host_left(points[0])
        return p.x + total_left(points)
    }
}
'''
RIGHT = LEFT.replace("left", "right")
ENTRY = '''import left.{left}
import right.{right}

fn main() {
    print(left(2))
    print(right(5))
}
'''
PROVIDER = '''
#include <stddef.h>
#include <stdint.h>
struct Point { int32_t x, y; };
static struct Point moved(struct Point p) { p.x += p.y; return p; }
static int32_t total(const struct Point *p, size_t n) {
    int32_t sum = 0;
    for (size_t i = 0; i < n; ++i) sum += p[i].x;
    return sum;
}
struct Point host_left(struct Point p) { return moved(p); }
struct Point host_right(struct Point p) { return moved(p); }
int32_t total_left(const struct Point *p, size_t n) { return total(p, n); }
int32_t total_right(const struct Point *p, size_t n) { return total(p, n); }
'''


class DependencyRecordTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.entry, self.left, self.right = (self.root / name for name in ("main.crk", "left.crk", "right.crk"))
        self.restore()
        self.store = self.new_store()
        self.enterContext(patch.dict(program_join.COUNTS))

    def restore(self):
        self.entry.write_text(ENTRY)
        self.left.write_text(LEFT)
        self.right.write_text(RIGHT)

    def new_store(self):
        store = module_c.keep(program_join.keep(ModuleStore(self.entry), include_tests=False))
        store.entry_exports = store.scalar_imports = store.slice_imports = True
        store.record_imports = store.dependency_imports = store.dependency_records = True
        return store

    def compare(self):
        program_join.check_program(self.store)
        program_join.verify(self.store)
        result = module_c.emit(self.store)
        self.assertIsNotNone(result)
        self.assertIsNone(module_c.difference(result, module_c.clean(self.store)))
        self.store.keep_reached()
        return result

    def assert_falls_back(self, store):
        try: program_join.check_program(store)
        except WholeProgram: return
        self.assertIsNone(program_join.lowered_program(store))

    def test_edits_and_restoration_match_clean_lowering_and_emission(self):
        original = self.compare()
        self.assertEqual([self.store.numbers[path] for path in (self.left, self.right)], [1, 2])
        self.assertIsNone(module_c.difference(original, self.compare()))
        self.assertFalse(self.store.rechecked)
        self.left.write_text(LEFT.replace("x: 7", "x: 8"))
        self.compare()
        self.assertEqual(self.store.rechecked, [str(self.left)])
        # Both modules change the layout, so the header still has one struct.
        self.left.write_text(LEFT.replace("y: i32", "y: i64"))
        self.right.write_text(RIGHT.replace("y: i32", "y: i64"))
        self.compare()
        self.left.write_text(LEFT.replace("Point", "Place"))
        self.right.write_text(RIGHT)
        self.compare()
        self.restore()
        self.assertIsNone(module_c.difference(original, self.compare()))

    def test_different_layouts_of_one_name_need_the_whole_check(self):
        self.compare()
        self.right.write_text(RIGHT.replace("y: i32", "y: i64"))
        program_join.check_program(self.store)
        self.assertIsNone(program_join.lowered_program(self.store))
        self.right.write_text(RIGHT)
        self.compare()

    def test_unsupported_dependency_interfaces_are_refused_at_discovery(self):
        class Discovered(Exception):
            pass

        def discover(store):
            with patch.object(store, "module", side_effect=Discovered): store.check_modules()

        with self.assertRaises(Discovered): discover(self.new_store())
        for source in (LEFT.replace(POINT, 'extern "C" type Point;\n'),
                       LEFT.replace(POINT, ""),
                       LEFT.replace(POINT, "pub " + POINT),
                       LEFT.replace("y: i32", "y: Ptr(i32)"),
                       LEFT.replace("p: Point", "p: mut Point"),
                       LEFT + 'extern "C" type Unused { x: i32 }\n',
                       LEFT + 'export extern "C" fn exported(x: i32) -> i32 { return x }\n'):
            with self.subTest(source=source):
                self.left.write_text(source)
                with self.assertRaisesRegex(WholeProgram, "^C interface$"): discover(self.new_store())
        self.left.write_text(LEFT)
        store = self.new_store()
        store.dependency_records = False
        with self.assertRaisesRegex(WholeProgram, "^C interface$"): discover(store)

    def test_layout_in_a_public_signature_falls_back(self):
        self.left.write_text(LEFT + "pub fn origin() -> Point { return Point { x: 0, y: 0 } }\n")
        self.entry.write_text(ENTRY.replace("{left}", "{left, origin}").replace("print(left(2))", "print(origin().x)"))
        self.assert_falls_back(self.store)

    def test_module_number_of_another_import_order_falls_back(self):
        # A fresh build numbers right first, and its number is in the name of the struct.
        self.compare()
        self.entry.write_text(ENTRY.replace("import left.{left}\nimport right.{right}", "import right.{right}\nimport left.{left}"))
        self.assert_falls_back(self.store)
        self.store = self.new_store()
        self.compare()

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("clang"), "hosted Linux and Clang")
    def test_linked_rounds_match_ordinary_builds(self):
        obj = self.root / "points.o"
        subprocess.run(["clang", "-std=c11", "-fPIC", "-x", "c", "-c", "-", "-o", obj],
                       input=PROVIDER, text=True, check=True, timeout=30)
        out = self.root / "out"
        options = ("--target", "native", "--native-artifact", "exe", "--foreign-object", str(obj))
        watch = Script(self.entry, out, [], *options, incremental=True)

        def save(number, source, expected):
            self.left.write_text(source)
            watch.round(number, {str(self.left)} if number > 1 else set())
            report = watch.rounds[-1]
            self.assertEqual((report.status, report.incremental), (0, True), report.errors)
            self.assertEqual(printed(out), expected)
            fresh = self.root / str(number)
            status, _, errors = ordinary("build", *options, "-o", fresh, self.entry)
            self.assertEqual(status, 0, errors)
            for name in ("module.imports.h", "module.c", "module.h", "module.json"):
                self.assertEqual((out / name).read_bytes(), (fresh / name).read_bytes(), name)

        save(1, LEFT, ["12", "18"])
        store = watch.store
        save(2, LEFT.replace("y: 1", "y: 4"), ["15", "18"])
        self.assertIs(watch.store, store)
        save(3, LEFT, ["12", "18"])


if __name__ == "__main__":
    unittest.main()
