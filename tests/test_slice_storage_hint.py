"""E360 for storage passed to a generic []T parameter names the element type and both fixes."""
import unittest

from crank_lang.frontend.frontend import compile_source

FIRST = 'fn first(comptime T:Type, items:[]T)->T { return items[0] }\n'
RAISE = 'fn raise(comptime T:Type, items:mut []T) {}\n'
ZIP = 'fn zip(comptime A:Type, comptime B:Type, left:[]A, right:[]B) {}\n'
STABLE = "is not determined by the call's arguments"
# tooling/lsp_call.py offers its slice quick fix on this part of the hint.
QUICK_FIX = 'which does not match []'


def diagnostics(source):
    return compile_source(source)[3]


class SliceStorageHint(unittest.TestCase):
    def only(self, source):
        found = diagnostics(source)
        self.assertEqual([d.code for d in found], ['E360'], [d.message for d in found])
        self.assertIn(STABLE, found[0].message)
        self.assertIn(QUICK_FIX, found[0].hint)
        self.assertIn('exactly; write the comptime arguments.', found[0].hint)
        return found[0]

    def test_array_names_the_element_and_both_spellings(self):
        issue = self.only(FIRST + 'fn f(){ let table=[4]i32 {1,5,2,8} let b=first(table) }')
        self.assertEqual(issue.message, "Comptime parameter T of first " + STABLE)
        self.assertIn('T is inferred only from a slice, and this argument is an array of i32.', issue.hint)
        self.assertIn('Pass view(table) to infer T, or write first(i32, ...).', issue.hint)
        self.assertEqual(issue.token.text, 'table')

    def test_declaration_is_a_related_location(self):
        issue = self.only(FIRST + 'fn f(){ let table=[4]i32 {1,5,2,8} let b=first(table) }')
        self.assertEqual(len(issue.notes), 1)
        message, token = issue.notes[0]
        self.assertEqual(message, 'Parameter items is declared here as []T')
        self.assertEqual(token.text, 'items')
        self.assertLess(token.start, issue.token.start)

    def test_mutable_slice_does_not_suggest_a_view(self):
        issue = self.only(RAISE + 'fn f(){ mut table=[2]u8 {1,2} raise(mut table) }')
        self.assertIn('this argument is an array of u8. Write raise(u8, ...).', issue.hint)
        self.assertNotIn('view(', issue.hint)

    def test_several_comptime_parameters_name_the_one_that_is_missing(self):
        issue = self.only(ZIP + 'fn f(){ let a=[1]i64 {1} let b=[1]u8 {2} zip(view(a), b) }')
        self.assertIn('Comptime parameter B of zip', issue.message)
        self.assertIn('Pass view(b) to infer B, or write B = u8 in zip(A, B, ...).', issue.hint)

    def test_other_mismatches_keep_the_plain_hint(self):
        source = 'fn g(comptime N:usize, xs:[N+1]i32){}\nfn f(){ g([2]i32 {1,2}) }'
        issue = diagnostics(source)[0]
        self.assertEqual(issue.code, 'E360')
        self.assertTrue(issue.hint.endswith('exactly; write the comptime arguments.'), issue.hint)
        self.assertEqual(tuple(issue.notes), ())

    def test_acceptance_is_unchanged(self):
        for call in ('first(view(table))', 'first(i32, table)'):
            with self.subTest(call=call):
                source = FIRST + 'fn f(){ let table=[4]i32 {1,5,2,8} let b=' + call + ' }'
                self.assertEqual([d.code for d in diagnostics(source)], [])


if __name__ == '__main__':
    unittest.main()
