"""Generic declarations and applied constructor parity."""
import unittest

from crank_lang.frontend.frontend import lex
from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class GenericDataTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_generic_data_through_owned_construction(self):
        source = (parser.ROOT / 'examples' / 'generic-data.crk').read_text()
        self.assert_matches_frontend(source[:source.index('match borrow')] + '}', steps=500000)

    def test_multiple_parameters_and_nested_applications(self):
        for source in (
            'pub type Pair(comptime T:Type, comptime U: Type) { x:T, y:U }',
            'pub enum Choice(comptime T:Type) { None, Some(Pair(T, T)) }',
            'fn f(){ return ns.Pair(a.X, map.Map(Key, Value)) { x, y: Box(u8) { value: 1 } } }',
            'fn f(){ if check(Box(i32) { x }) {} while predicate(T) { break } }',
            'fn f(){ let a = Box(m.T,) {} return Box(i32) { x: 1 }.x }',
        ):
            with self.subTest(source=source):
                self.assert_matches_frontend(source)

    def test_first_fault(self):
        for source in (
            'enum Foo(T:Type){ X(T) }', 'type Box(comptime T: Type,) {}',
            'enum E(comptime N: ) {}', 'type Pair(comptime T Type) {}',
            'fn f(){ return Box(1) { x } }', 'fn f(){ return Box(A, Pair(T, x+1)) {} }',
            'fn f(){ return Box(Bad()) {} }',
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

    def test_parameter_limit(self):
        source = 'type Data(' + 'comptime T:Type,' * 256 + 'comptime U:Type) {}'
        run = self.parse_worker(source, timeout=60, steps=2000000)
        self.assertEqual(run.returncode, 0, run.stderr)
        _, error = _flat_tree(source, run.stdout)
        self.assertEqual((error[0], int(error[2])), ('E004', source.rindex('comptime')))
