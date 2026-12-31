"""Copied functions and records keep token places through the closing brace."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from crank_lang.incremental import program_join
from crank_lang.incremental.module_store import ModuleStore

GENERIC = """pub fn same(comptime T: Type, x: T) -> T {
    // } and nested braces do not end the function
    if true { return x }
    return x
}
"""
MAIN = """import lib.{same}
fn main() { print(same(i32, 1)) }
"""


class SpecializationPositions(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.lib, self.entry = root / "lib.crk", root / "main.crk"
        self.store = program_join.keep(ModuleStore(self.entry))

    def verify(self, provider, importer, *, reuse=False):
        before = self.store.modules.get(self.entry)
        self.lib.write_text(provider, encoding="utf-8")
        self.entry.write_text(importer, encoding="utf-8")
        checked = program_join.check_program(self.store)
        self.assertEqual(checked.diagnostics, [])
        program_join.verify(self.store)
        after = self.store.modules[self.entry]
        self.assertEqual(after is before, reuse)
        if reuse:
            self.assertEqual(checked.modules, [str(self.lib)])
        return after

    def reject(self, provider, importer, code):
        self.lib.write_text(provider, encoding="utf-8")
        self.entry.write_text(importer, encoding="utf-8")
        checked = self.store.check()
        self.assertEqual([d.code for d in checked.diagnostics], [code])
        self.assertEqual(checked.diagnostics, ModuleStore(self.entry).check().diagnostics)

    def test_trailing_comments_and_next_declaration_do_not_move_a_copy(self):
        importer = self.verify(GENERIC, MAIN)
        self.assertIn(self.lib, importer.kept.places)
        self.assertTrue(importer.kept.instances)
        for suffix in ("// after }\n", "/// Formatting λ\nfn extra() {}\n",
                       "/// Another line\nfn extra() {}\n", "\n", ""):
            with self.subTest(suffix=suffix):
                self.verify(GENERIC + suffix, MAIN, reuse=True)

    def test_moved_copy_and_interior_tokens_still_invalidate_on_edit_and_undo(self):
        self.verify(GENERIC, MAIN)
        for changed in ("\n" + GENERIC, GENERIC.replace("return x\n", "return  x\n"),
                        GENERIC.replace("if true", "if false")):
            with self.subTest(changed=changed):
                self.verify(changed, MAIN)
                self.verify(GENERIC, MAIN)

    def test_reuse_checks_imported_facts_even_when_template_positions_agree(self):
        template = """pub fn choose(comptime start: usize, a: []u8, b: []u8) -> []u8 {
    let result = pick(a, b)
    return result[start..]
}
"""
        helper = "pub fn pick(a: []u8, b: []u8) -> []u8 { return a }\n"
        caller = """import lib.{choose}
fn main() { print(choose(0, view("a"), view("b")).len) }
"""
        self.verify(template + helper, caller)
        self.verify(template + "// next\n" + helper, caller, reuse=True)
        self.verify(template + helper.replace("return a", "return b"), caller)
        self.verify(template + helper, caller)

    def test_capture_changes_and_failure_recovery(self):
        template = "pub fn apply(x: i32, f: ref fn(i32) -> i32) -> i32 { return f(x) }\n"
        caller = """import lib.{apply}
fn main() {
    let factor: i32 = 3
    print(apply(1, fn [copy factor](x) { return x * factor }))
}
"""
        self.verify(template, caller)
        self.verify(template + "// next\n", caller, reuse=True)
        self.verify(template, caller.replace("copy factor", "ref factor"))
        self.verify(template, caller)
        self.reject(template, caller.replace("copy factor", "copy missing"), "E235")
        self.verify(template, caller)

    def test_trait_removal_after_template_and_repair(self):
        template = """pub trait Read { fn read(self: ref Self) -> i32 }
pub type Item { n: i32 }
pub fn read(comptime T: Type, item: ref T) -> i32 where T: Read { return Read.read(item) }
"""
        implementation = "impl Read for Item { fn read(self: ref Self) -> i32 { return self.n } }\n"
        caller = """import lib.{Item, read}
fn main() {
    let item = Item { n: 1 }
    print(read(Item, ref item))
}
"""
        self.verify(template + implementation, caller)
        self.verify(template + "// next\n" + implementation, caller, reuse=True)
        self.reject(template, caller, "E223")
        self.verify(template + implementation, caller)

    def test_generic_record_positions(self):
        record = "pub type Box(comptime T: Type) { value: T }\n"
        caller = """import lib.{Box}
fn main() {
    let box = Box(i32) { value: 1 }
    print(box.value)
}
"""
        importer = self.verify(record, caller)
        self.assertIn(self.lib, importer.kept.places)
        self.assertTrue(importer.kept.copied)
        self.verify(record + "// end\n", caller, reuse=True)
        self.verify(record.replace("value:", " value:"), caller)
        self.verify(record, caller)

    def test_cache_without_ends_still_invalidates_a_moved_copy(self):
        from crank_lang.tooling.lsp_store import EditorParseCache
        cache = self.store.parse_cache = EditorParseCache()
        self.verify(GENERIC, MAIN)
        moved = GENERIC.replace("return x\n", "return  x\n")
        cache.preflight(self.lib, moved)
        self.verify(moved, MAIN)
        self.assertEqual(cache.store_hits, 1)
        self.verify(GENERIC, MAIN)

    def test_only_the_later_copy_moves_between_two_importers(self):
        later = GENERIC.replace("same", "other")
        first, second = self.lib.with_name("first.crk"), self.lib.with_name("second.crk")
        first.write_text("import lib.{same}\npub fn one() -> i32 { return same(i32, 1) }\n")
        second.write_text("import lib.{other}\npub fn two() -> i32 { return other(i32, 2) }\n")
        self.entry.write_text("import first.{one}\nimport second.{two}\nfn main() { print(one(), two()) }\n")
        self.lib.write_text(GENERIC + later)
        program_join.check_program(self.store)
        program_join.verify(self.store)
        untouched = self.store.modules[first]
        for gap in ("/// next\n", ""):
            self.lib.write_text(GENERIC + gap + later)
            checked = program_join.check_program(self.store)
            self.assertEqual(checked.modules, [str(self.lib), str(second)])
            self.assertIs(self.store.modules[first], untouched)
            program_join.verify(self.store)

    def test_returned_borrow_remains_live_after_reuse(self):
        source = """pub type Pick(comptime T: Type) { value: ref T }
pub fn pick(comptime T: Type, item: ref T) -> Pick(T) {
    return Pick(T) { value: ref item }
}
"""
        caller = """import lib.{pick}
fn read(data: mut Buffer(u8)) -> u8 {
    let pair = pick(data)
    let first = pair.value[0]
    data[0] = 2
    return first
}
fn main() {}
"""
        self.verify(source, caller)
        source += "// end\n"
        self.verify(source, caller, reuse=True)
        invalid = caller.replace("    data[0] = 2\n", "").replace("    let first", "    data[0] = 2\n    let first")
        self.reject(source, invalid, "E715")
        self.verify(source, caller)
