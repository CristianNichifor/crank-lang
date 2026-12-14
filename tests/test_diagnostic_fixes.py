"""A rejected program is told what to write instead, and what it is told compiles."""
import tempfile
import unittest
from pathlib import Path

from crank_lang.frontend.modules import compile_path

VARIANTS = 'enum Next { Line { start: usize, end: usize }, Word(i32), End }\nfn main() { let next = NEXT }\n'
LOOKUP = 'IMPORTfn look(m: ref map.Map(u64)) -> u64 {\n    match map.find(m, view("a")) {\n' \
         '        OPTION.Some(v) { return v }\n        OPTION.None { return 0 }\n    }\n}\nfn main() {}\n'


class DiagnosticFixes(unittest.TestCase):
    def check(self, source):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'main.crk'
            path.write_text(source)
            return compile_path(path)[2]

    def fixed(self, rejected, code, words, accepted):
        found = self.check(rejected)
        self.assertEqual([d.code for d in found][:1], [code])
        self.assertIn(words, found[0].message + ' ' + found[0].hint)
        self.assertEqual(self.check(accepted), [])

    def test_a_bare_variant_with_a_payload_names_its_constructor(self):
        for bare, told, right in (
                ('Next.Word', 'Write Next.Word(value).', 'Next.Word(1)'),
                ('Next.Line', 'Write Next.Line { start: usize, end: usize }.', 'Next.Line { start: 1, end: 2 }')):
            with self.subTest(bare=bare):
                self.fixed(VARIANTS.replace('NEXT', bare), 'E190', told, VARIANTS.replace('NEXT', right))
        self.assertEqual(self.check(VARIANTS.replace('NEXT', 'Next.End')), [])

    def test_an_unknown_bare_variant_is_called_unknown(self):
        found = self.check(VARIANTS.replace('NEXT', 'Next.Stop'))
        self.assertEqual([(d.code, d.message) for d in found], [('E190', 'Unknown variant Next.Stop')])

    def test_a_field_named_like_a_variant_is_read(self):
        self.assertEqual(self.check('type P { End: i32 }\nenum Next { End }\n'
                                    'fn main() { let next = P { End: 1 }\n print(next.End) }\n'), [])

    def test_a_match_on_an_enum_out_of_scope_names_the_import(self):
        self.fixed(LOOKUP.replace('IMPORT', 'import "core:map"\n').replace('OPTION', 'Option'), 'E190',
                   'Write import "core:option" and name the variant option.Option.Some.',
                   LOOKUP.replace('IMPORT', 'import "core:map"\nimport "core:option"\n').replace('OPTION', 'option.Option'))

    def test_buffer_of_a_record_names_the_calls_that_take_one(self):
        program = 'import "base:mem"\nerror Error { include mem.Error }\ntype Item { line: u32 }\nfn f() -> Error!void {\n    mut heap = system_allocator()\n    let items = try CALL\n    return\n}\nfn main() {}\n'
        self.fixed(program.replace('CALL', 'buffer(Item, mut heap, 2)'), 'E108', 'buffer_reserve(T, mut allocator, capacity)',
                   program.replace('CALL', 'buffer_reserve(Item, mut heap, 2)'))


if __name__ == '__main__':
    unittest.main()
