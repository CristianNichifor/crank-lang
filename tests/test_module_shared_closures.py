"""A closure or named target inside a shared import has one identity in joined IR."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from crank_lang.incremental import program_join
from crank_lang.incremental.module_store import ModuleStore
from crank_lang.ir.stable_names import StableNames


LEAF = """pub fn adjust(x: i32) -> i32 {
    print(x)
    return x
}
"""
PROVIDER = """import leaf.{adjust}

pub fn apply(comptime n: usize, x: i32) -> i32 {
    let factor = x + 1
    return take(x, fn [copy factor](value) { return adjust(value) * factor })
}

pub fn take(x: i32, f: ref fn(i32) -> i32) -> i32 { return f(x) }
"""
CALLER = """import provider.{apply, take}
import leaf.{adjust}

pub fn invoke() -> i32 {
    return apply(1, 4) + take(3, adjust)
}
"""
MAIN = """import left.{lhs}
import right.{rhs}

fn main() {
    let heap = system_allocator()
    print(lhs() + rhs())
}
"""


class SharedClosureTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.entry = root / 'main.crk'
        self.leaf = root / 'leaf.crk'
        self.provider = root / 'provider.crk'
        self.left = root / 'left.crk'
        self.right = root / 'right.crk'
        self.entry.write_text(MAIN)
        self.leaf.write_text(LEAF)
        self.provider.write_text(PROVIDER)
        self.left.write_text(CALLER.replace('invoke', 'lhs'))
        self.right.write_text(CALLER.replace('invoke', 'rhs'))
        self.store = program_join.keep(ModuleStore(self.entry))

    def verify(self, *, constructs=False):
        result = program_join.check_program(self.store)
        self.assertEqual(result.diagnostics, [])
        self.assertIsNone(result.whole)
        ir = program_join.verify(self.store)
        names = StableNames(ir.module_names, ir.made_names)
        for path, label in ((self.left, 'lhs'), (self.right, 'rhs')):
            module = self.store.modules[path]
            fn = next(fn for name, fn in module.imported.items() if module.stable(name) == label)
            self.assertEqual(fn.memory.constructs, {'system'} if constructs else set())
        return sorted(names.text(name) for name in ir.functions if name in ir.made_names)

    def test_generic_literal_and_shared_named_target_follow_changes_and_repair(self):
        expected = self.verify()
        self.assertEqual(len(expected), 3)  # one literal and two specializations of take
        self.leaf.write_text(LEAF.replace('return x', 'let space = system_allocator()\n    return x'))
        self.assertEqual(self.verify(constructs=True), expected)
        self.provider.write_text(PROVIDER.replace('copy factor', 'copy missing'))
        failed = self.store.check()
        self.assertEqual([d.code for d in failed.diagnostics], ['E235'])
        self.assertEqual(failed.diagnostics, ModuleStore(self.entry).check().diagnostics)
        self.provider.write_text(PROVIDER.replace('copy factor', 'ref factor'))
        self.verify(constructs=True)
        self.provider.write_text(PROVIDER)
        self.leaf.write_text(LEAF)
        self.assertEqual(self.verify(), expected)

    def test_shared_copy_does_not_depend_on_import_or_request_order(self):
        expected = self.verify()
        self.entry.write_text(MAIN.replace('import left.{lhs}\nimport right.{rhs}', 'import right.{rhs}\nimport left.{lhs}'))
        self.assertEqual(self.verify(), expected)
        self.store = program_join.keep(ModuleStore(self.entry))
        self.assertEqual(self.verify(), expected)
        self.right.write_text(CALLER.replace('invoke', 'rhs').replace('apply(1, 4)', 'apply(2, 4)'))
        self.assertEqual(self.verify(), expected)
        self.right.write_text(CALLER.replace('invoke', 'rhs').replace('take(3, adjust)', 'take(3, fn (x) { return x })'))
        self.assertEqual(len(self.verify()), 5)
        self.right.write_text(CALLER.replace('invoke', 'rhs'))
        self.assertEqual(self.verify(), expected)
