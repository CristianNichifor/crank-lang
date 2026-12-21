"""base:atomic lowers to compiler __atomic builtins on native only, and checks its orderings."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from crank_lang.backends.c.backend import CBackend
from crank_lang.ir.ir import lower
from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path

ROOT = Path(__file__).resolve().parents[1]


def emitted_c(path, *, profile="hosted"):
    _, checker, diagnostics, _ = compile_path(path)
    assert not diagnostics, diagnostics
    source, _ = CBackend(lower(checker), profile=profile).generate()
    return source


def diagnostic_code(source):
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "main.crk"
        path.write_text(source)
        _, _, diagnostics, _ = compile_path(path)
        return diagnostics[0].code if diagnostics else None


PRELUDE = 'import "base:atomic"\n'


class NativeLoweringTest(unittest.TestCase):
    def test_atomic_program_uses_builtins_on_native_only(self):
        source = emitted_c(ROOT / "tests" / "pass" / "atomic-cell.crk")
        # No header: a native freestanding object may include none (E721).
        self.assertNotIn("stdatomic", source)
        for operation in ("__atomic_load_n", "__atomic_store_n", "__atomic_exchange_n",
                          "__atomic_fetch_add", "__atomic_compare_exchange_n"):
            self.assertIn(operation, source)
        # Every atomic body has a plain Wasm twin while memory is not shared.
        self.assertGreaterEqual(source.count("#ifndef __wasm__\n{ "), 5)

    def test_native_freestanding_object_holds_atomics(self):
        # Outside the kernel target (no --no-trap) base:atomic needs no header (E721);
        # the kernel target itself still rejects it (E767).
        with tempfile.TemporaryDirectory() as folder:
            build = [sys.executable, str(ROOT / "crank"), "build", str(ROOT / "tests" / "pass" / "atomic-cell.crk"),
                     "-o", folder, "--target", "native", "--profile", "freestanding"]
            result = subprocess.run(build, capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            evidence = json.loads((Path(folder) / "module.freestanding.json").read_text())
            self.assertEqual(evidence["undefined_symbols"], [])
            kernel = subprocess.run(build + ["--no-trap"], capture_output=True, text=True, timeout=120)
            self.assertIn("error[E767]", kernel.stdout + kernel.stderr)

    def test_program_without_atomics_has_no_header(self):
        source = emitted_c(ROOT / "tests" / "pass" / "wrapping-add-widths.crk")
        self.assertNotIn("stdatomic", source)
        self.assertNotIn("_Atomic", source)


ORDERINGS = ROOT / "tests" / "pass" / "atomic-orderings.crk"


WIDE_CELLS = """import "base:atomic"
type Slot { tag: u8, hits: atomic.AtomicCell(i64), more: u8, count: atomic.AtomicCell(u64) }
fn main() {
    let s = Slot { tag: 1, hits: atomic.cell(i64, 2), more: 3, count: atomic.cell(u64, 4) }
    print(atomic.wrapping_add(i64, s.hits, 1, atomic.MemoryOrder.sequentially_consistent) + atomic.load(i64, s.hits, atomic.MemoryOrder.relaxed))
}
"""


class Wasm32LayoutTest(unittest.TestCase):
    def test_64_bit_cells_keep_8_byte_alignment_on_wasm32(self):
        """The 64-bit builtins stay lock-free only on 8-byte aligned storage (shared-atomics-design.md section 5)."""
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "wide.crk"
            source.write_text(WIDE_CELLS)
            subprocess.run([sys.executable, str(ROOT / "crank"), "build", "-o", str(Path(folder) / "out"), "--target", "wasm",
                            "--wasm-backend", "clang", str(source)], check=True, capture_output=True, cwd=ROOT, timeout=120)
            layouts = json.loads((Path(folder) / "out" / "module.layouts.json").read_text())["targets"]["wasm32"]
        cells = [layout for layout in layouts.values()
                 if layout["kind"] == "struct" and [f["name"] for f in layout.get("fields", [])] == ["f_value"]
                 and layout["fields"][0]["layout"]["size"] == 8]
        self.assertEqual(len(cells), 2)
        for cell in cells: self.assertEqual((cell["size"], cell["alignment"]), (8, 8))
        slot = next(layout for name, layout in layouts.items() if name.endswith("Slot"))
        self.assertEqual(slot["alignment"], 8)
        self.assertEqual({f["name"]: f["offset"] for f in slot["fields"]}, {"f_tag": 0, "f_hits": 8, "f_more": 16, "f_count": 24})


class OrderingLoweringTest(unittest.TestCase):
    def test_unsafe_orderings_keep_their_own_memory_order(self):
        source = emitted_c(ORDERINGS)
        for order in ("RELAXED", "ACQUIRE", "RELEASE", "ACQ_REL", "SEQ_CST"):
            self.assertIn(f"__ATOMIC_{order}", source)

    def test_orderings_map_by_member_name_not_position(self):
        source = emitted_c(ORDERINGS)
        # Order is { relaxed, sequentially_consistent, acquire, release, acquire_release }: tags 1..5.
        self.assertIn(".tag == 1 ? __ATOMIC_RELAXED", source)
        self.assertIn(".tag == 3 ? __ATOMIC_ACQUIRE", source)
        self.assertIn(".tag == 4 ? __ATOMIC_RELEASE", source)
        self.assertIn(".tag == 5 ? __ATOMIC_ACQ_REL", source)

    def test_forbidden_orderings_fall_back_to_seq_cst(self):
        source = emitted_c(ORDERINGS)
        for line in source.splitlines():
            if "__atomic_load_n" in line:
                self.assertNotIn("__ATOMIC_RELEASE", line)
                self.assertNotIn("__ATOMIC_ACQ_REL", line)
            if "__atomic_store_n" in line:
                self.assertNotIn("__ATOMIC_ACQUIRE", line)


def aarch64_disassembly(march):
    # Select the header-free Crank runtime too. Clang's -ffreestanding alone
    # leaves the hosted runtime dependent on a Linux target SDK.
    source = emitted_c(ORDERINGS, profile="freestanding")
    with tempfile.TemporaryDirectory() as folder:
        c_path, object_path = Path(folder) / "main.c", Path(folder) / "main.o"
        c_path.write_text(source)
        subprocess.run(["clang", "--target=aarch64-linux-gnu", f"-march={march}", "-O2", "-fno-inline", "-std=c11",
                        "-ffreestanding", "-nostdlibinc", "-I", str(ROOT / 'runtime/c'), "-c", str(c_path), "-o", str(object_path)],
                       check=True)
        return subprocess.run(["llvm-objdump", "-d", "--no-show-raw-insn", str(object_path)],
                              check=True, capture_output=True, text=True).stdout


@unittest.skipUnless(shutil.which("clang") and shutil.which("llvm-objdump"), "needs clang and llvm-objdump")
class AArch64LoweringTest(unittest.TestCase):
    def test_armv8_uses_acquire_release_loads_stores_and_exclusives(self):
        text = aarch64_disassembly("armv8-a")
        self.assertIn("ldar\tw", text)     # acquire load of Cell(u32)
        self.assertIn("stlr\tw", text)     # release store of Cell(u32)
        self.assertIn("ldaxr\t", text)     # acquire_release read-modify-write
        self.assertIn("stlxr\t", text)
        self.assertIn("ldxrb\t", text)     # release swap: no acquire half
        self.assertIn("stlxrb\t", text)

    def test_armv8_1_uses_lse_with_the_requested_ordering(self):
        text = aarch64_disassembly("armv8.1-a")
        self.assertIn("ldaddal\t", text)   # acquire_release wrapping_add
        self.assertIn("casal\t", text)     # acquire_release compare_exchange
        self.assertIn("swplb\t", text)     # release swap of Cell(u8)


class GenericCellTest(unittest.TestCase):
    def checked(self, source):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "main.crk"
            path.write_text(PRELUDE + source)
            _, checker, diagnostics, _ = compile_path(path)
            return checker, diagnostics

    def test_nested_cell_in_generic_result_checked_once_per_element(self):
        source = """
import "base:mem"
type Point { x: i32 }
type Storage(comptime T: Type) { slots: Buffer(atomic.AtomicCell(T)) }
fn make(comptime T: Type, heap: mut Allocator, initial: T) -> mem.Error!Storage(T) {
    mut slots = try buffer.reserve(atomic.AtomicCell(T), mut heap, 1)
    try buffer.push(mut slots, atomic.cell(T, initial))
    return Storage(T) { slots: move slots }
}
fn main() -> mem.Error!void {
    mut heap = system_allocator()
    let a = try make(str, mut heap, "sample")
    let b = try make(str, mut heap, "another")
    let c = try make(Point, mut heap, Point { x: 2 })
}
"""
        _, diagnostics = self.checked(source)
        self.assertEqual([(d.code, d.message) for d in diagnostics], [
            ("E760", "atomic.AtomicCell(str) is not allowed"),
            ("E760", "atomic.AtomicCell(Point) is not allowed"),
        ])

    def test_invalid_annotation_precedes_initializer_mismatch(self):
        _, diagnostics = self.checked("fn main() { let c: atomic.AtomicCell(str) = atomic.cell(u32, 0) }")
        self.assertEqual(diagnostics[0].code, "E760")

    def test_inferred_cell_first_specialized_during_lowering(self):
        checker, diagnostics = self.checked("""
fn wrapped(comptime T: Type, value: T) -> T {
    let c = atomic.cell(value)
    return atomic.load(c, atomic.MemoryOrder.relaxed)
}
fn main() {
    let value: str = "another"
    print(wrapped(value))
}
""")
        self.assertEqual(diagnostics, [])
        with self.assertRaises(Fault) as caught:
            lower(checker)
        self.assertEqual(caught.exception.diagnostic.code, "E760")
        self.assertIn("atomic.AtomicCell(str)", str(caught.exception))

    def test_supported_cells_and_unrelated_names(self):
        checker, diagnostics = self.checked("""
type AtomicCell(comptime T: Type) { sample: T }
type Holder(comptime T: Type) { cell: atomic.AtomicCell(T) }
fn make(comptime T: Type, value: T) -> Holder(T) {
    return Holder(T) { cell: atomic.cell(value) }
}
fn main() {
    let a = make(true)
    let b = make(u64, 42)
    let c = AtomicCell(f64) { sample: 3.0 }
    assert(atomic.load(a.cell, atomic.MemoryOrder.relaxed))
    assert_equal(atomic.load(b.cell, atomic.MemoryOrder.relaxed), 42)
}
""")
        self.assertEqual(diagnostics, [])
        lower(checker)


class OrderingCheckTest(unittest.TestCase):
    def check(self, body):
        return diagnostic_code(PRELUDE + "fn main() -> i32 {\n" + body + "\n}\n")

    def test_safe_orderings_pass(self):
        self.assertIsNone(self.check("let c = atomic.cell(u32, 1)\natomic.store(u32, c, 2, atomic.MemoryOrder.relaxed)\n"
                                     "return atomic.load(u32, c, atomic.MemoryOrder.sequentially_consistent) as i32"))

    def test_cell_of_string_is_e760(self):
        self.assertEqual(self.check("let c = atomic.cell(str, \"sample\")\nreturn 0"), "E760")

    def test_field_annotation_of_string_cell_is_e760(self):
        self.assertEqual(diagnostic_code(PRELUDE + "type Gauge { level: atomic.AtomicCell(str) }\nfn main() -> i32 { return 0 }\n"),
                         "E760")

    def test_local_annotation_of_record_cell_is_e760(self):
        self.assertEqual(diagnostic_code(PRELUDE + "type Point { x: i32 }\nfn main() -> i32 {\n"
                                         "let c: atomic.AtomicCell(Point) = atomic.cell(Point, Point { x: 1 })\nreturn 0\n}\n"), "E760")

    def test_annotated_string_cell_reports_e760_once(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "main.crk"
            path.write_text(PRELUDE + "fn main() -> i32 {\nlet c: atomic.AtomicCell(str) = atomic.cell(str, \"sample\")\nreturn 0\n}\n")
            _, _, diagnostics, _ = compile_path(path)
        self.assertEqual([d.code for d in diagnostics], ["E760"])

    def test_parameter_annotation_of_string_cell_is_e760(self):
        self.assertEqual(diagnostic_code(PRELUDE + "fn read(c: ref atomic.AtomicCell(str)) -> i32 { return 0 }\n"
                                         "fn main() -> i32 { return 0 }\n"), "E760")

    def test_generic_field_cell_waits_for_its_argument(self):
        self.assertIsNone(diagnostic_code(PRELUDE + "type Holder(comptime T: Type) { c: atomic.AtomicCell(T) }\n"
                                          "fn main() -> i32 { return 0 }\n"))

    def test_integer_cell_annotations_pass(self):
        self.assertIsNone(diagnostic_code(PRELUDE + "type Gauge { level: atomic.AtomicCell(u64) }\n"
                                          "fn read(c: ref atomic.AtomicCell(i64)) -> i32 { return 0 }\nfn main() -> i32 { return 0 }\n"))

    def test_ordering_from_a_binding_is_e762(self):
        self.assertEqual(self.check("let o = atomic.MemoryOrder.sequentially_consistent\nlet c = atomic.cell(u32, 1)\n"
                                    "return atomic.load(u32, c, o) as i32"), "E762")

    def test_acquire_outside_unsafe_is_e763(self):
        self.assertEqual(self.check("let c = atomic.cell(u32, 1)\nreturn atomic.load(u32, c, atomic.MemoryOrder.acquire) as i32"), "E763")

    def test_acquire_load_inside_unsafe_passes(self):
        self.assertIsNone(self.check("let c = atomic.cell(u32, 1)\nunsafe {\n"
                                     "return atomic.load(u32, c, atomic.MemoryOrder.acquire) as i32\n}"))

    def test_store_acquire_is_e763(self):
        self.assertEqual(self.check("let c = atomic.cell(u32, 1)\nunsafe {\n"
                                    "atomic.store(u32, c, 2, atomic.MemoryOrder.acquire)\n}\nreturn 0"), "E763")

    def test_compare_exchange_release_failure_is_e763(self):
        self.assertEqual(self.check("let c = atomic.cell(u32, 1)\nunsafe {\n"
                                    "let r = atomic.compare_exchange(u32, c, 1, 2, atomic.MemoryOrder.sequentially_consistent, atomic.MemoryOrder.release)\n}\n"
                                    "return 0"), "E763")


if __name__ == "__main__":
    unittest.main()
