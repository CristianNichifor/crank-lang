"""Lowered literal range checks report the first failure in source preorder."""
import unittest

from crank_lang.frontend.frontend import Fault, compile_source
from crank_lang.ir.ir import _validate_literals, lower

SOURCE = '''fn main() {
 mut a: u8 = 1
 if a == 2 {
  a = 3
 } else {
  a = 4
 }
 let b: i32 = -5
 while a == 6 {
  a = 7
 }
}'''


class LiteralValidationTests(unittest.TestCase):
    def literals(self):
        _, _, checker, diagnostics = compile_source(SOURCE)
        self.assertEqual(diagnostics, [], [d.message for d in diagnostics])
        function = lower(checker).functions['main']
        found, pending = {}, [function]
        while pending:
            node = pending.pop()
            if node.kind == 'literal':
                found[abs(node.value)] = node
            pending.extend(node.children)
            for key in ('body', 'else'): pending.extend(node.attrs.get(key, ()))
        return function, found

    def first_failure(self, overflowing):
        function, found = self.literals()
        for value in overflowing:
            found[value].value = 1 << 40
        with self.assertRaises(Fault) as caught:
            _validate_literals(function)
        return caught.exception.diagnostic

    def test_lowered_tree_is_valid(self):
        function, found = self.literals()
        self.assertEqual(sorted(found), [1, 2, 3, 4, 5, 6, 7])
        _validate_literals(function)

    def test_first_failure_follows_children_body_else_order(self):
        # Statement order, then an if condition before its body before its else,
        # and a negated literal through its signed copy.
        for overflowing, line in (((7, 1), 2), ((4, 3), 4), ((4, 2), 3), ((7, 5), 8), ((7, 6), 9), ((7,), 10)):
            with self.subTest(overflowing=overflowing):
                diagnostic = self.first_failure(overflowing)
                self.assertEqual(diagnostic.code, 'E103')
                self.assertEqual(diagnostic.token.line, line)
                self.assertIn('Literal is outside', diagnostic.message)

    def test_negated_literal_is_checked_with_its_sign(self):
        function, found = self.literals()
        found[5].value = 1 << 31
        _validate_literals(function)
        found[5].value = (1 << 31) + 1
        with self.assertRaises(Fault) as caught:
            _validate_literals(function)
        self.assertEqual(caught.exception.diagnostic.message, 'Literal is outside i32 range')


if __name__ == '__main__':
    unittest.main()
