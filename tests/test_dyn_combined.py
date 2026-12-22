"""Imported projections, supertraits and field reborrows retain their original storage."""
from pathlib import Path
from tempfile import TemporaryDirectory
import shutil
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import concrete_calls, verification
from tools.checks.conformance import checked
from tools.checks.fuzz_differential import execute_checked


LIBRARY = """pub trait Read { fn get(self: ref Self) -> i32 }
pub trait Full: Read { fn next(self: ref Self) -> i32 }
pub trait Write { fn put(self: mut Self, n: i32) }
pub type Cell { n: i32 }
pub type Box(comptime T: Type) { cell: Cell, data: T }
pub type Slot { item: mut dyn Write }
impl Read for Cell { fn get(self: ref Self) -> i32 { return self.n } }
impl Full for Cell { fn next(self: ref Self) -> i32 { return self.n + 1 } }
impl Write for Cell { fn put(self: mut Self, n: i32) { self.n += n } }
pub fn borrow(x: ref Box(i32)) -> ref dyn Full { return dyn(Full, ref x.cell) }
pub fn change(x: mut Box(i32)) -> mut dyn Write { return dyn(Write, mut x.cell) }
pub fn pair(src: ref dyn Read, first: mut dyn Write, second: mut dyn Write) {
    let n = Read.get(src)
    Write.put(mut first, n)
    Write.put(mut second, n + 1)
}
pub fn forward(x: mut dyn Write) -> mut dyn Write { return x }
pub fn check(v: ref dyn Read) { assert_equal(Read.get(v), 4) }
"""

MAIN = """import lib.{Read, Full, Write, Cell, Box, Slot, borrow, change, pair, forward, check}
fn run() -> i32 {
    mut src = Box(i32) { cell: Cell { n: 4 }, data: 2 }
    mut a = Box(i32) { cell: Cell { n: 0 }, data: 3 }
    mut b = Cell { n: 1 }
    let one: ref dyn Full = borrow(src)
    let copy: ref dyn Full = one
    let x: mut dyn Write = change(mut a)
    let y: mut dyn Write = forward(mut x)
    let box = Slot { item: dyn(Write, mut b) }
    let z: mut dyn Write = forward(mut box.item)
    pair(copy, mut y, mut z)
    Write.put(mut box.item, 5)
    src.cell.n += 1
    return src.cell.n + a.cell.n + b.n
}
fn main() { print(run()) }
"""


class CombinedDispatchTests(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        (self.root / "lib.crk").write_text(LIBRARY)
        self.path = self.root / "main.crk"

    def compile(self, source=MAIN):
        self.path.write_text(source)
        with verification("native"):
            ir = checked(self.path)
            concrete_calls(ir, "replay")
            return ir

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang required")
    def test_interleaved_views_and_resumed_field(self):
        results = execute_checked(self.compile(), self.root, False)
        self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"})
        for backend, result in results.items():
            self.assertEqual(result, {"status": "exit:0", "output": b"20\n"}, backend)

    def test_exclusive_ancestors_and_aliases_remain_suspended(self):
        for action in ("b.n += 1", "a.cell.n += 1", "src.cell.n += 1", "defer check(copy)",
                       "defer Write.put(mut z, 2)", "Write.put(mut box.item, 3)",
                       "let w: mut dyn Write = forward(mut box.item)",
                       "pair(copy, mut x, mut y)", "pair(copy, mut z, mut box.item)",
                       "pair(copy, mut box.item, dyn(Write, mut b))"):
            with self.subTest(action=action), self.assertRaises(Fault) as failed:
                self.compile(MAIN.replace("    pair(copy", "    " + action + " pair(copy"))
            self.assertEqual(failed.exception.diagnostic.code, "E172")

    def test_duplicate_forwarding_of_same_field(self):
        source = MAIN.replace("    let z: mut dyn Write = forward(mut box.item)", "")
        with self.assertRaises(Fault) as failed:
            self.compile(source.replace("mut y, mut z", "mut box.item, mut box.item"))
        self.assertEqual(failed.exception.diagnostic.code, "E172")

    def test_replay_rejects_lost_or_substituted_lenders(self):
        for defect in ("empty", "ancestor", "substitution"):
            with self.subTest(defect=defect), verification("native"):
                ir = self.compile()
                binds = {n.value: n for n in ir.functions["run"].children if n.kind == "bind"}
                ids = {key: n.attrs["binding"] for key, n in binds.items()}
                child = ir.binding_info[ids["z"]]["origins"]
                self.assertIn(ids["b"], child)
                if defect == "empty":
                    ir.binding_info[ids["box"]]["origins"].clear()
                elif defect == "ancestor":
                    child.remove(ids["b"])
                else:
                    # Even forged, matching origin sets cannot change the typed lender.
                    binds["z"].children[0].children[1].children[0].attrs["binding"] = ids["b"]
                with self.assertRaisesRegex(IRInvariantError, "lender"):
                    concrete_calls(ir, "damaged")
