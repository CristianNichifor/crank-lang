"""Shared fields in an imported generic retain their origins across edits."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from crank_lang.incremental import program_join
from crank_lang.incremental.module_store import ModuleStore


DECLARATION = """pub type Pick(comptime T: Type) { value: ref T }

pub fn pick(comptime T: Type, item: ref T) -> Pick(T) {
    return Pick(T) { value: ref item }
}
"""
CONSUMER = """import source.{Pick, pick}

pub fn select(items: ref Buffer(u8)) -> Pick(Buffer(u8)) {
    return pick(items)
}
"""
MAIN = """import source.{pick}
import consumer.{select}

fn read(data: mut Buffer(u8)) -> u8 {
    let pair = select(data)
    let first = pair.value[0]
    data[0] = 2
    return first
}

fn main() {
    let n: i32 = 3
    let selected = pick(n)
    print(selected.value)
}
"""


class ImportedReferenceFields(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.provider = root / 'source.crk'
        self.consumer = root / 'consumer.crk'
        self.entry = root / 'main.crk'
        self.provider.write_text(DECLARATION)
        self.consumer.write_text(CONSUMER)
        self.entry.write_text(MAIN)
        self.store = program_join.keep(ModuleStore(self.entry))

    def verify(self):
        result = program_join.check_program(self.store)
        self.assertEqual(result.diagnostics, [])
        self.assertIsNone(result.whole)
        program_join.verify(self.store)

    def rejected(self, code):
        result = self.store.check()
        self.assertEqual([d.code for d in result.diagnostics], [code])
        self.assertEqual(result.diagnostics, ModuleStore(self.entry).check().diagnostics)

    def test_returned_owner_borrow_survives_import_reuse_and_repair(self):
        self.verify()
        self.verify()
        self.assertEqual(self.store.rechecked, [])
        self.entry.write_text(MAIN.replace('    data[0] = 2\n', '').replace(
            '    let first', '    data[0] = 2\n    let first'))
        self.rejected('E715')
        self.entry.write_text(MAIN)
        self.verify()

    def test_bad_slice_argument_points_to_the_imported_reference_field(self):
        self.verify()
        self.consumer.write_text(CONSUMER.replace("Pick(Buffer(u8))", "Pick([]u8)"))
        self.rejected("E172")
        diagnostic, = self.store.check().diagnostics
        self.assertEqual(Path(diagnostic.token.file), self.consumer)
        self.assertIn("value cannot borrow a slice", diagnostic.message)
        self.assertIn("already borrows", diagnostic.hint)
        (_, field), = diagnostic.notes
        self.assertEqual((Path(field.file), field.line, field.text), (self.provider, 1, "value"))
        self.provider.write_text("\n" + DECLARATION)
        self.rejected("E172")
        self.assertEqual(self.store.check().diagnostics[0].notes[0][1].line, 2)
        self.consumer.write_text(CONSUMER)
        self.verify()

    def test_nested_reference_argument_names_the_path_and_accepts_a_direct_parameter(self):
        consumer = CONSUMER + """
type Row { selected: Pick(i32) }
type Box(comptime T: Type) { item: T }
fn inspect(row: Box(Row)) -> i32 { return row.item.selected.value }
"""
        self.consumer.write_text(consumer)
        self.rejected("E172")
        diagnostic, = self.store.check().diagnostics
        self.assertIn("cannot be a type argument", diagnostic.message)
        self.assertIn("parameter", diagnostic.hint)
        self.assertEqual((Path(diagnostic.token.file), diagnostic.token.text), (self.consumer, "row"))
        self.assertEqual([(Path(t.file), t.text) for _, t in diagnostic.notes],
                         [(self.consumer, "selected"), (self.provider, "value")])
        self.assertIn("Reference field value", diagnostic.notes[-1][0])
        self.provider.write_text("\n" + DECLARATION)
        self.rejected("E172")
        self.assertEqual(self.store.check().diagnostics[0].notes[-1][1].line, 2)
        self.consumer.write_text(consumer.replace("Box(Row)", "Row").replace("row.item.", "row."))
        self.verify()

    def test_shared_field_edit_invalidates_both_specializations(self):
        self.verify()
        self.provider.write_text(DECLARATION.replace('value: ref item', 'value: item'))
        self.rejected('E714')
        self.provider.write_text(DECLARATION.replace('value', 'held'))
        self.entry.write_text(MAIN.replace('.value', '.held'))
        self.verify()
        self.provider.write_text(DECLARATION)
        self.entry.write_text(MAIN)
        self.verify()
