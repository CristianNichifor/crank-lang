"""Escaping closure boundary diagnostics: the hint names the capture and what to write."""
from pathlib import Path
import unittest

from crank_lang.frontend.closures import capture_hint
from crank_lang.frontend.frontend import Node, compile_source

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = ('import "base:mem"\n\n'
           'fn main() -> mem.ArenaError!void {\n'
           '    mut heap = system_allocator()\n'
           '    mut space = try arena(mut heap, 64)\n'
           '    let k: i32 = 3\n'
           '    let items = try buffer.reserve(i32, mut heap, 2)\n'
           '    let f = try closure_in(mut space, %s)\n'
           '    return\n'
           '}\n')


def first(literal):
    *_, diagnostics = compile_source(PROGRAM % literal)
    return diagnostics[0]


class EscapingCaptureHints(unittest.TestCase):
    def test_uncaptured_scalar_is_added_with_copy(self):
        found = first('fn [](x: i32) -> i32 { return x + k }')
        self.assertEqual(found.code, 'E229')
        self.assertIn('Closure uses k without capturing it', found.message)
        self.assertIn('[copy k]: fn [copy k](x) { ... }', found.hint)

    def test_uncaptured_owner_is_added_with_move(self):
        found = first('fn [copy k](x: i32) -> i32 { return x + k + items[0] }')
        self.assertEqual(found.code, 'E229')
        self.assertIn('Closure uses items without capturing it', found.message)
        self.assertIn('[move items]: fn [copy k, move items](x) { ... }', found.hint)
        self.assertNotIn('copy items', found.hint)

    def test_borrowing_capture_names_the_mode_to_write(self):
        for literal, head in (('fn [ref k](x: i32) -> i32 { return x + k }', 'fn [copy k](x) { ... }'),
                              ('fn [copy k, ref items](x: i32) -> i32 { return x + k }', 'fn [copy k, move items](x) { ... }')):
            with self.subTest(literal=literal):
                found = first(literal)
                self.assertEqual(found.code, 'E232')
                self.assertIn('An escaping closure cannot capture with ref', found.message)
                self.assertIn('Escaping closures own their environment: capture with copy or move.', found.hint)
                self.assertIn(head, found.hint)
                self.assertIn('ref fn', found.hint)

    def test_copy_of_an_owner_shows_the_move(self):
        found = first('fn [copy k, copy items](x: i32) -> i32 { return x + k }')
        self.assertEqual(found.code, 'E232')
        self.assertIn('Cannot copy-capture owner items', found.message)
        self.assertIn('Capture it with move', found.hint)
        self.assertIn('fn [copy k, move items](x) { ... }', found.hint)

    def test_move_of_plain_data_shows_the_copy_and_the_type(self):
        found = first('fn [move k](x: i32) -> i32 { return x + k }')
        self.assertEqual(found.code, 'E232')
        self.assertIn('move capture of k needs an owner', found.message)
        self.assertIn('Capture it with copy', found.hint)
        self.assertIn('fn [copy k](x) { ... }', found.hint)
        self.assertIn('i32', found.hint)

    def test_duplicate_and_shadowing_captures_say_what_to_change(self):
        for literal, message in (('fn [copy k, copy k](x: i32) -> i32 { return x + k }', 'Duplicate capture k'),
                                 ('fn [copy k](k: i32) -> i32 { return k }', 'Closure parameter k shadows a capture')):
            with self.subTest(literal=literal):
                found = first(literal)
                self.assertEqual(found.code, 'E235')
                self.assertIn(message, found.message)
                self.assertIn('capture list', found.hint)

    def test_accepted_programs_stay_accepted(self):
        for name in ('closures-escaping.crk', 'closures-escaping-move.crk'):
            with self.subTest(name=name):
                *_, diagnostics = compile_source((ROOT / 'examples' / name).read_text(encoding="utf-8"))
                self.assertEqual(diagnostics, [])

    def test_borrowed_closure_hint_keeps_copy_by_default(self):
        literal = Node('closure', None, None, [], {
            'captures': [Node('capture', None, 'a', attrs={'mode': 'ref'})], 'params': [Node('param', None, 'x')]})
        self.assertEqual(capture_hint(literal, 'b'),
                         'Add it to the capture list, e.g. [copy b]: fn [ref a, copy b](x) { ... }.')
        self.assertEqual(capture_hint(literal, 'b', 'move'),
                         'Add it to the capture list, e.g. [move b]: fn [ref a, move b](x) { ... }.')


if __name__ == '__main__':
    unittest.main()
