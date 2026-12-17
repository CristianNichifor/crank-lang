"""for-in over Iterable types lowers to the hand-written cursor loop before any backend runs."""
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import compile_path
from crank_lang.interpreter.runtime import Interpreter

ROOT = Path(__file__).resolve().parent
EXPECTED = ["19", "19", "0", "42", "1512"]
# base.iter trait, read-only use of the walked collection, text bytes.
BASE_EXPECTED = ["46", "11", "12", "21", "22", "4"]
REJECTS = {
    "iteration-mutates-collection.crk": "E112", "iteration-moves-collection.crk": "E112",
    "iteration-mutates-through-call.crk": "E112", "iteration-mutates-outer-collection.crk": "E112",
    "iteration-mutable-item.crk": "E391", "iteration-temporary-collection.crk": "E390",
    "iteration-not-implemented.crk": "E223", "iteration-without-trait.crk": "E103",
    "iteration-cursor-type-differs.crk": "E221", "iteration-unknown-associated-type.crk": "E392",
    "iteration-pushes-collection.crk": "E112", "iteration-mutable-inner-loop.crk": "E112",
    "iteration-generic-unbounded.crk": "E392", "iteration-generic-not-implemented.crk": "E223",
    "iteration-code-points-outlive.crk": "E715", "iteration-slab-push.crk": "E112",
    "ref-mut-view-record.crk": "E172",
}
LIBRARY = """module walk
pub trait Iterable {
    type Item
    type Cursor
    fn start(self: ref Self) -> Cursor
    fn has_item(self: ref Self, cursor: Cursor) -> bool
    fn item(self: ref Self, cursor: Cursor) -> Item
    fn advance(self: ref Self, cursor: Cursor) -> Cursor
}
"""
MAIN = """module main
import walk.{Iterable}
type Countdown { from: u32 }
impl Iterable for Countdown {
    fn start(self: ref Countdown) -> u32 { return self.from }
    fn has_item(self: ref Countdown, cursor: u32) -> bool { return cursor > 0 }
    fn item(self: ref Countdown, cursor: u32) -> u32 { return cursor }
    fn advance(self: ref Countdown, cursor: u32) -> u32 { return cursor - 1 }
}
fn main() {
    let c = Countdown { from: 3 }
    for n in c { print(n) }
}
"""


def compile_file(path):
    _, checker, diagnostics, _ = compile_path(path)
    if diagnostics:
        d = diagnostics[0]
        raise Fault(d.code, d.message, d.token, d.hint)
    return lower(checker)


def kinds(node, found):
    found.add(node.kind)
    for child in node.children: kinds(child, found)
    for key in ("body", "else", "arms"):
        for child in node.attrs.get(key, []): kinds(child, found)
    return found


class IterationTests(unittest.TestCase):
    def test_for_in_reaches_the_backends_as_a_while_loop_of_direct_calls(self):
        ir = compile_file(ROOT / "pass" / "iteration-for-in.crk")
        self.assertNotIn("for", kinds(ir.functions["sum_for"], set()))
        self.assertIn("Iterable__Ring__has_item", ir.functions)
        self.assertNotIn("Iterable__has_item", ir.functions)
        lines = []
        Interpreter(ir, lines.append).run()
        self.assertEqual(lines, EXPECTED)

    def test_reject_fixtures(self):
        for name, code in REJECTS.items():
            with self.subTest(fixture=name):
                self.assertEqual((ROOT / "reject" / name).read_text().splitlines()[0], f"// expect: {code}")
                with self.assertRaises(Fault) as raised: compile_file(ROOT / "reject" / name)
                self.assertEqual(raised.exception.diagnostic.code, code)

    def test_imported_trait_drives_for_in(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "walk.crk").write_text(LIBRARY)
            (Path(folder) / "main.crk").write_text(MAIN)
            ir = compile_file(Path(folder) / "main.crk")
        lines = []
        Interpreter(ir, lines.append).run()
        self.assertEqual(lines, ["3", "2", "1"])

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang are required")
    def test_fixture_agrees_on_four_backends(self):
        from tools.checks import fuzz_differential as fuzz
        with tempfile.TemporaryDirectory() as folder:
            results = fuzz.execute((ROOT / "pass" / "iteration-for-in.crk").read_text(), folder)
        self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"})
        self.assertFalse(fuzz.divergence(results), results)
        self.assertEqual(results["interpreter"]["status"], "exit:0")
        self.assertEqual(results["interpreter"]["output"].decode().split(), EXPECTED)

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang are required")
    def test_base_iter_module_and_collection_reads_agree_on_four_backends(self):
        from tools.checks import fuzz_differential as fuzz
        with tempfile.TemporaryDirectory() as folder:
            results = fuzz.execute((ROOT / "pass" / "iteration-base.crk").read_text(), folder)
        self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"})
        self.assertFalse(fuzz.divergence(results), results)
        self.assertEqual(results["interpreter"]["status"], "exit:0")
        self.assertEqual(results["interpreter"]["output"].decode().split(), BASE_EXPECTED)

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang are required")
    def test_bounded_generic_functions_agree_on_four_backends(self):
        from tools.checks import fuzz_differential as fuzz
        with tempfile.TemporaryDirectory() as folder:
            results = fuzz.execute((ROOT / "pass" / "iteration-generic.crk").read_text(), folder)
        self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"})
        self.assertFalse(fuzz.divergence(results), results)
        self.assertEqual(results["interpreter"]["status"], "exit:0")
        self.assertEqual(results["interpreter"]["output"].decode().split(), ["5", "5", "10", "2", "16"])

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang are required")
    def test_borrowed_items_and_map_entries_agree_on_four_backends(self):
        from tools.checks import fuzz_differential as fuzz
        with tempfile.TemporaryDirectory() as folder:
            results = fuzz.execute((ROOT / "pass" / "iteration-collections.crk").read_text(), folder)
        self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"})
        self.assertFalse(fuzz.divergence(results), results)
        self.assertEqual(results["interpreter"]["status"], "exit:0")
        self.assertEqual(results["interpreter"]["output"].decode().split(), ["13", "15", "55", "true"])

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang are required")
    def test_slab_and_text_code_points_agree_on_four_backends(self):
        from tools.checks import fuzz_differential as fuzz
        with tempfile.TemporaryDirectory() as folder:
            results = fuzz.execute((ROOT / "pass" / "iteration-slab-text.crk").read_text(), folder)
        self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"})
        self.assertFalse(fuzz.divergence(results), results)
        self.assertEqual(results["interpreter"]["status"], "exit:0")
        self.assertEqual(results["interpreter"]["output"].decode().split(), ["253", "50390374122", "7"])


if __name__ == "__main__":
    unittest.main()
