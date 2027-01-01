"""Ordinary enum declarations and positional constructors in the bounded parser."""
import unittest

from crank_lang.frontend.frontend import lex
from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class EnumTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_direct_aggregates_constructors(self):
        source = (parser.ROOT / 'examples' / 'direct-aggregates.crk').read_text()
        header = source[source.index('enum Choice'):source.index('}', source.index('enum Choice')) + 1]
        constructors = source[source.index('export extern "C" fn choices('):source.index('fn recursive(')]
        self.assert_matches_frontend(header + '\n' + constructors)

    def test_payload_types_and_unit_variants(self):
        for source in (
            'pub enum Value { None, Number(i32), Item(m.Item); Bytes([]u8) }',
            'enum Empty {} enum Tags { private; Other( // gap\n [2]Pair(m.Item, u8)),; }',
            'error Read { Bad } enum Mode { Bad, Good } fn f(){ return Mode.Bad }',
            'enum E { X X Y } fn g(){ return E.Y }',
        ):
            with self.subTest(source=source):
                self.assert_matches_frontend(source)

    def test_first_fault(self):
        for source in ('enum A { Void(void) }', 'enum E { private Hide }', 'enum E { Missing() }',
                       'pub enum E { X(i32, u8) }', 'enum E { A', 'enum E { Y(m.) }'):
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

    def test_declaration_limits(self):
        for source, code, word in (
            ('enum Foo(comptime T: Type) where T: Equal { X(T) }', 'E900', 'where'),
            ('enum Bar { X { field: u8 } }', 'E900', '{ field'),
            ('enum Size { X(' + '[]' * 24 + 'u8) }', 'E003', 'u8'),
        ):
            with self.subTest(source=source):
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual((error[0], int(error[2])), (code, source.index(word)))
