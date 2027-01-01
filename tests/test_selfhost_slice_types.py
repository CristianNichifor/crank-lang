"""Slice annotations and parameter modes in the bounded Crank parser."""
import unittest

from crank_lang.frontend.frontend import lex
from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class SliceTypeTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_parser_prepare_signature(self):
        source = (parser.ROOT / 'selfhost' / 'parser.crk').read_text()
        start = source.index('fn prepare(')
        header = source[start:source.index('{', start)]
        self.assertIn('tokens: []Token, state: mut State', header)
        self.assert_matches_frontend(header + '{}')

    def test_scalar_named_and_applied_elements(self):
        for source in (
            'pub fn f(data: []u8, spare: mut []u8, limit: mut usize, n: ref i32) -> []u8 { return data }',
            'type Row { items: mut []foo.Item, nested: [][]u8 } fn row(values: ref []Row) {}',
            'export fn f(x:mut [ // gap\r\n ] Pair([]u8, m.Item),) -> E![][]m.Item using IO {}',
            'type Rows { table: Table([]Token, []Key) } fn x(a: []T)->Pair([]T, U) {}',
        ):
            with self.subTest(source=source):
                self.assert_matches_frontend(source)

    def test_first_slice_type_fault(self):
        for source in (
            'fn f(x: [] ) {}', 'fn f(x: mut []) {}', 'fn f(x: mut [) {}',
            'fn f(x:ref []m.) {}', 'fn f()->[]', 'fn f(x: []!u8) {}',
            'type T { items: []fail }', 'fn f(x:mut) {}',
        ):
            with self.subTest(source=source):
                _, diagnostic = _python_tree(source)
                token = diagnostic.token
                tokens, _ = lex(source)
                index = next(i for i, t in enumerate(tokens) if t.start == token.start)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual(error[0], diagnostic.code)
                self.assertEqual(tuple(map(int, error[1:])),
                                 (index, token.start, token.end, token.line, token.col))

    def test_slice_and_application_share_depth(self):
        prefix = 'fn f(x: mut Pair(' + '[]' * 22
        self.assert_matches_frontend(prefix + 'u8)) {}')
        source = prefix + '[]u8)) {}'
        run = self.parse_worker(source)
        self.assertEqual(run.returncode, 0, run.stderr)
        _, error = _flat_tree(source, run.stdout)
        self.assertEqual(error[0], 'E003')
        start = source.index('u8')
        self.assertEqual(tuple(map(int, error[2:])), (start, start + 2, 1, start + 1))
