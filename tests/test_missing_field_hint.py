"""Member lookup hints use only fields visible at the access site."""
from pathlib import Path
import tempfile
import unittest

from crank_lang.frontend.modules import compile_path


class MissingFieldHintTests(unittest.TestCase):
    def diagnostic(self, source, library=None):
        with tempfile.TemporaryDirectory() as directory:
            main = Path(directory) / 'main.crk'
            if library:
                main.with_name('lib.crk').write_text(library)
            main.write_text(source + '\nfn main() {}\n')
            diagnostics = compile_path(main)[2]
        self.assertEqual([d.code for d in diagnostics], ['E107'])
        return diagnostics[0]

    def test_split_pair_fallback(self):
        diagnostic = self.diagnostic('''import "core:bytes"
import "core:option"

fn width(line: []u8) -> i32 {
    match bytes.split_once(line, '=') {
        option.Option.Some(parts) { return parts.after.len as i32 }
        option.Option.None { return -1 }
    }
}''')
        self.assertEqual(diagnostic.message, 'Type SplitPair has no field after')
        self.assertEqual(diagnostic.hint, 'Available fields are left and right.')

    def test_privacy_applies_before_spelling_and_listing(self):
        library = 'pub type Box { private hidden: i32, count: i32 }\n'
        access = 'fn get(b: Box) -> i32 { return b.hiden }'
        self.assertEqual(self.diagnostic(library + access).hint, "Did you mean 'hidden'?")
        diagnostic = self.diagnostic('import lib.{Box}\n' + access, 'module lib\n' + library)
        self.assertEqual(diagnostic.hint, 'The available field is count.')
        private = 'module lib\npub type Box { private hidden: i32 }\n'
        self.assertEqual(self.diagnostic('import lib.{Box}\n' + access, private).hint, '')

    def test_limit_display_without_limiting_typo_search(self):
        fields = ', '.join(f'n{i}: i32' for i in range(6))
        prefix = f'type Row {{ {fields}, temperature: i32 }}\nfn get(row: Row) -> i32 {{ return row.'
        self.assertEqual(self.diagnostic(prefix + 'missing }').hint,
                         'Available fields include n0, n1, n2, n3, n4, n5.')
        self.assertEqual(self.diagnostic(prefix + 'temprature }').hint, "Did you mean 'temperature'?")

    def test_non_record(self):
        self.assertEqual(self.diagnostic('fn get(x: i32) -> i32 { return x.value }').hint, '')
