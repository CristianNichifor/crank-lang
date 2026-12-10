"""base:atomic lowers to C11 stdatomic.h on native only, and checks its orderings."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend import CBackend
from ir import lower
from modules import compile_path

ROOT = Path(__file__).resolve().parents[1]


def emitted_c(path):
    _, checker, diagnostics, _ = compile_path(path)
    assert not diagnostics, diagnostics
    source, _ = CBackend(lower(checker)).generate()
    return source


def diagnostic_code(source):
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "main.uni"
        path.write_text(source)
        _, _, diagnostics, _ = compile_path(path)
        return diagnostics[0].code if diagnostics else None


PRELUDE = "import base.atomic.{Cell,Order,cell,load,store,compare_exchange}\n"


class NativeLoweringTest(unittest.TestCase):
    def test_atomic_program_uses_stdatomic_on_native_only(self):
        source = emitted_c(ROOT / "tests" / "pass" / "atomic-cell.uni")
        self.assertIn("#include <stdatomic.h>", source)
        for operation in ("atomic_load_explicit", "atomic_store_explicit", "atomic_exchange_explicit",
                          "atomic_fetch_add_explicit", "atomic_compare_exchange_strong_explicit"):
            self.assertIn(operation, source)
        # Every atomic body has a plain Wasm twin while memory is not shared.
        self.assertEqual(source.count("atomic_load_explicit"), source.count("const _Atomic"))
        self.assertGreaterEqual(source.count("#ifndef __wasm__\n{ "), 5)

    def test_program_without_atomics_has_no_header(self):
        source = emitted_c(ROOT / "tests" / "pass" / "wrapping-add-widths.uni")
        self.assertNotIn("stdatomic", source)
        self.assertNotIn("_Atomic", source)


class OrderingCheckTest(unittest.TestCase):
    def check(self, body):
        return diagnostic_code(PRELUDE + "fn main() -> i32 {\n" + body + "\n}\n")

    def test_safe_orderings_pass(self):
        self.assertIsNone(self.check("mut c = cell(u32, 1)\nstore(u32, mut c, 2, Order.relaxed())\n"
                                     "return load(u32, c, Order.seq_cst()) as i32"))

    def test_cell_of_float_is_e760(self):
        self.assertEqual(self.check("let c = cell(f32, 1.0)\nreturn 0"), "E760")

    def test_field_annotation_of_float_cell_is_e760(self):
        self.assertEqual(diagnostic_code(PRELUDE + "type Gauge { level: Cell(f32) }\nfn main() -> i32 { return 0 }\n"),
                         "E760")

    def test_local_annotation_of_record_cell_is_e760(self):
        self.assertEqual(diagnostic_code(PRELUDE + "type Point { x: i32 }\nfn main() -> i32 {\n"
                                         "let c: Cell(Point) = cell(Point, Point { x: 1 })\nreturn 0\n}\n"), "E760")

    def test_parameter_annotation_of_float_cell_is_e760(self):
        self.assertEqual(diagnostic_code(PRELUDE + "fn read(c: ref Cell(f64)) -> i32 { return 0 }\n"
                                         "fn main() -> i32 { return 0 }\n"), "E760")

    def test_generic_field_cell_waits_for_its_argument(self):
        self.assertIsNone(diagnostic_code(PRELUDE + "type Holder(comptime T: Type) { c: Cell(T) }\n"
                                          "fn main() -> i32 { return 0 }\n"))

    def test_integer_cell_annotations_pass(self):
        self.assertIsNone(diagnostic_code(PRELUDE + "type Gauge { level: Cell(u64) }\n"
                                          "fn read(c: ref Cell(i64)) -> i32 { return 0 }\nfn main() -> i32 { return 0 }\n"))

    def test_ordering_from_a_binding_is_e762(self):
        self.assertEqual(self.check("let o = Order.seq_cst()\nlet c = cell(u32, 1)\n"
                                    "return load(u32, c, o) as i32"), "E762")

    def test_acquire_outside_unsafe_is_e763(self):
        self.assertEqual(self.check("let c = cell(u32, 1)\nreturn load(u32, c, Order.acquire()) as i32"), "E763")

    def test_acquire_load_inside_unsafe_passes(self):
        self.assertIsNone(self.check("let c = cell(u32, 1)\nunsafe {\n"
                                     "return load(u32, c, Order.acquire()) as i32\n}"))

    def test_store_acquire_is_e763(self):
        self.assertEqual(self.check("mut c = cell(u32, 1)\nunsafe {\n"
                                    "store(u32, mut c, 2, Order.acquire())\n}\nreturn 0"), "E763")

    def test_compare_exchange_release_failure_is_e763(self):
        self.assertEqual(self.check("mut c = cell(u32, 1)\nunsafe {\n"
                                    "let r = compare_exchange(u32, mut c, 1, 2, Order.seq_cst(), Order.release())\n}\n"
                                    "return 0"), "E763")


if __name__ == "__main__":
    unittest.main()
