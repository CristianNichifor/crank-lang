"""Alias declarations and original use sites before type substitution."""
import unittest

from crank_lang.frontend.frontend import lex
from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class AliasTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_constants_and_aliases(self):
        source = (parser.ROOT / 'tests/pass/const-alias.crk').read_text()
        self.assert_matches_frontend(source, steps=1500000)

    def test_channel_declarations(self):
        source = (parser.ROOT / 'core/sync.crk').read_text()
        self.assert_matches_frontend(source[:source.index('fn load(')], steps=1500000)

    def test_forward_aliases_preserve_spelling(self):
        source = ('fn f(a: Row) -> Row { let item: Row = a return item }\n'
                  'pub(package) type Row = // original target\n Pair(Index, Index); type Index = u32')
        self.assert_matches_frontend(source)
        tree, _ = _python_tree(source)
        function, row, index = tree[4]
        self.assertEqual(function[4][0][3], 'Row')
        self.assertEqual(function[4][2][3], 'Row')
        self.assertEqual(row[2], ('Row', 2, 'Pair(Index, Index)'))
        self.assertEqual(index[2], ('Index', 0, 'u32'))

    def test_alias_targets(self):
        for source in (
            'type Id = u32; pub type Result = io.Error!u32; type Callback = fn(i32)->void',
            'type Slice = []u8 type Table = [2]Slice fn f(x:Slice){ let y: []u8 = x }',
            'type Item = Row(i32) fn f(){ let a: Row(i32) = Item { id: 1 } }',
        ):
            with self.subTest(source=source):
                self.assert_matches_frontend(source)

    def test_syntax_diagnostics(self):
        for source in ('type Alias =', 'type Alias = [2]', 'type Alias = !i32',
                       'type Alias = lib.', 'pub type Box(comptime T:Type) = T', 'type Alias = Box()'):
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

    def test_shared_type_depth(self):
        source = 'type Alias = Error!' + '[]' * 23 + 'u8'
        run = self.parse_worker(source)
        self.assertEqual(run.returncode, 0, run.stderr)
        _, error = _flat_tree(source, run.stdout)
        self.assertEqual((error[0], int(error[2])), ('E003', source.index('u8')))
