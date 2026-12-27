"""Sibling importers can instantiate the same mutable iterator generic."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from crank_lang.incremental import module_c, program_join
from crank_lang.incremental.module_store import ModuleStore

SHARED = """import "base:iter"
pub type Pair { items: [2]i64, len: usize }
pub type Lone { value: i64 }
impl iter.MutableIterable for Pair {
    fn start(self: ref Pair) -> usize { return 0 }
    fn has_item(self: ref Pair, cursor: usize) -> bool { return cursor < self.len }
    fn item(self: mut Pair, cursor: usize) -> mut i64 { return mut self.items[cursor] }
    fn advance(self: ref Pair, cursor: usize) -> usize { return cursor + 1 }
}
impl iter.MutableIterable for Lone {
    fn start(self: ref Lone) -> usize { return 0 }
    fn has_item(self: ref Lone, cursor: usize) -> bool { return cursor < 1 }
    fn item(self: mut Lone, cursor: usize) -> mut i64 { return mut self.value }
    fn advance(self: ref Lone, cursor: usize) -> usize { return cursor + 1 }
}
pub fn fill(comptime C: Type, c: mut C, z: C.Item) where C: iter.MutableIterable {
    for mut x in c { x = z }
}
"""
LEFT = """import shared.{Pair, fill}
pub fn left() -> i64 {
    mut pair = Pair { items: [2]i64 { 1, 2 }, len: 2 }
    fill(Pair, mut pair, 4)
    return pair.items[0]
}
"""
RIGHT = """import shared.{Lone, fill}
pub fn right() -> i64 {
    mut lone = Lone { value: 3 }
    fill(Lone, mut lone, 5)
    return lone.value
}
"""
MAIN = """import left.{left}
import right.{right}
fn main() {
    print(left(), right())
}
"""


class ModuleMutableCopyTests(TestCase):
    def test_sibling_mutable_iterator_copies_match_fresh_after_edit_and_revert(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            for name, source in (("shared", SHARED), ("left", LEFT), ("right", RIGHT), ("main", MAIN)):
                (root / f"{name}.crk").write_text(source, encoding="utf-8")
            left = root / "left.crk"
            store = module_c.keep(ModuleStore(root / "main.crk"))
            outputs = []
            same_type = RIGHT.replace("right()", "left()")
            for source, expected_copies in ((LEFT, 2), (same_type, 1), (LEFT, 2)):
                left.write_text(source, encoding="utf-8")
                program_join.check_program(store)
                ir = program_join.lowered_program(store, verified=True)
                self.assertIsNotNone(ir)
                self.assertIsNotNone(module_c.emit(store, verified=True))
                copies = {name: origin for name, origin in ir.made_names.items() if "__fill__for_mut_" in name}
                self.assertEqual(len(copies), expected_copies)
                self.assertEqual(len(set(copies.values())), expected_copies)
                outputs.append(ir)
            self.assertTrue(program_join.difference(outputs[1], outputs[0], 1))
            self.assertEqual(program_join.difference(outputs[2], outputs[0], 1), [])
