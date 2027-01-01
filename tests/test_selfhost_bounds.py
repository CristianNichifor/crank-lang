"""Bounds on functions and generic data in the bounded Crank parser."""
import unittest

from crank_lang.frontend.frontend import lex
from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class BoundTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_examples_and_libraries(self):
        for path in ('examples/generic-functions.crk', 'core/fixed_buffers.crk',
                     'tests/pass/generic-data-bounds.crk'):
            with self.subTest(path=path):
                self.assert_matches_frontend((parser.ROOT / path).read_text(), steps=1500000)

    def test_bounds_and_conditions_share_the_signature(self):
        for source in (
            'fn f(comptime T:Type, comptime N:usize) -> E!T using IO '
            'where N > 0, T: Equal + sort.Ordered, N <= 32, T: Other {}',
            'type Box(comptime T: Type, comptime U: Type) '
            'where U: a.B, T: C, U: D + // gap\n e.F { a:T, b:U }',
            'pub enum Option(comptime T:Type) where T: task.Givable + Equal { None, Value(T) }',
        ):
            with self.subTest(source=source):
                self.assert_matches_frontend(source)

    def test_syntax_and_bound_diagnostics(self):
        for source in (
            'fn f() where T: Item {}', 'fn f(comptime N:usize) where N: Item {}',
            'fn f(T: Type) where T: Item {}', 'fn f(comptime T:m.Type) where T: Item {}',
            'type Box(comptime T:Type) where U: Equal {}', 'enum E where T: Item {}',
            'fn f(comptime T:Type) where T: A + {}', 'fn f() where T: a. {}',
            'fn f() where T: Item {} fn g( {}', 'type Box(comptime T:Type) where T: A, {}',
        ):
            with self.subTest(source=source):
                _, diagnostic = _python_tree(source)
                token = diagnostic.token
                tokens, _ = lex(source)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual(error[0], diagnostic.code)
                self.assertEqual(tuple(map(int, error[1:])),
                                 (tokens.index(token), token.start, token.end, token.line, token.col))

    def test_limits(self):
        for declaration in ('fn f', 'enum E'):
            for bounds in ('T: ' + 'A + ' * 32 + 'Last', 'T: A, ' * 32 + 'Last: B'):
                source = declaration + '(comptime T: Type) where ' + bounds + ' {}'
                with self.subTest(source=source):
                    run = self.parse_worker(source, steps=500000)
                    self.assertEqual(run.returncode, 0, run.stderr)
                    _, error = _flat_tree(source, run.stdout)
                    self.assertEqual((error[0], int(error[2])), ('E004', source.index('Last')))
