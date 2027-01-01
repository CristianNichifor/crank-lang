"""Generic implementation head and method parity."""
import unittest

from crank_lang.frontend.frontend import lex
from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class GenericImplTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_examples(self):
        for path in ('tests/pass/traits-generic-impl.crk', 'base/task.crk'):
            with self.subTest(path=path):
                self.assert_matches_frontend((parser.ROOT / path).read_text(), steps=2000000)
        source = (parser.ROOT / 'core/map.crk').read_text()
        start = source.index('impl(comptime V: Type) iter.Iterable for Pairs(V)')
        self.assert_matches_frontend(source[start:source.index('\n}', start) + 2], steps=600000)

    def test_qualified_permutations_and_bounds(self):
        for source in (
            'impl(comptime A:Type, comptime B:Type) io.Read for map.Pair(B, A) '
            'where A: Equal, B: io.Read, A: task.Givable + sort.Ordered { fn read(self:ref Self) {} }',
            'impl(comptime T: Type) Iterable for Buffer(T) {}',
            'impl( // gap\n comptime V:Type) iter.Iterable for Map( V ) { fn start(self:ref Map(V))->usize {return 0} }',
        ):
            with self.subTest(source=source):
                self.assert_matches_frontend(source)

    def test_first_fault(self):
        for source in (
            'impl(T: Type) A for Box(T) {}', 'impl(comptime N: usize) A for Box(N) {}',
            'impl(comptime T: Type) A for Box(U) {}', 'impl(comptime T: Type) A for Box {}',
            'impl(comptime T: Type) A for Box(T,T) {}', 'impl(comptime T: Type) A for Box(Pair(T)) {}',
            'impl(comptime T: Type) A for Box(T) where U: Equal {}',
            'impl(comptime T: Type, comptime T:Type) A for Box(T,T) {}',
            'impl A for Box(T) {}', 'impl A for Box where T: Equal {}',
            'impl(comptime T:Type) A for Box(T) {} impl(comptime U:Type) A for Box(U) {}',
            'impl(comptime T:Type) A for Box(T) {fn f(){} fn f(){}}',
            'impl(comptime T:Type) A for Box(T) {} impl A for Box {}',
            'impl(comptime T:Type) A for Box(U) {} fn broken( {}',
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

    def test_bound_limit(self):
        source = 'impl(comptime T:Type) A for Box(T) where ' + 'T: Equal, ' * 32 + 'U: Equal {}'
        run = self.parse_worker(source, steps=500000)
        self.assertEqual(run.returncode, 0, run.stderr)
        _, error = _flat_tree(source, run.stdout)
        self.assertEqual((error[0], int(error[2])), ('E004', source.index('U:')))
