"""Distinct types before the checker adds nominal operation rules."""
import unittest

from crank_lang.frontend.frontend import lex
from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class DistinctTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_examples(self):
        for name in ('distinct-types/ids', 'distinct-types/main', 'distinct-generic'):
            with self.subTest(name=name):
                self.assert_matches_frontend((parser.ROOT / 'tests/pass' / (name + '.crk')).read_text(),
                                             steps=1500000)

    def test_operation_lists_and_contextual_keyword(self):
        for source in (
            'pub distinct type Path = Buffer(u8); pub(package) distinct type File = Path {}',
            'pub distinct type Key = ids.Pair(u32, u64) { unwrap, // gap\n wrap, base, };',
            'type Width = u32 distinct type Index = Width fn distinct(distinct:i32)->i32 { return distinct }',
            'pub distinct type Name = [4]u8 { wrap }',
        ):
            with self.subTest(source=source):
                self.assert_matches_frontend(source)

    def test_first_fault(self):
        for source in (
            'pub distinct type Name = [4]u8 { wrap } impl Equal for Name from fields',
            'distinct type Key(comptime T: Type) = T', 'distinct type Key = u64 { wrap }',
            'distinct type Key = u64 {}', 'pub distinct type Key = u64 { base_mut }',
            'pub distinct type Key = u64 { wrap, unwrap, wrap }', 'pub distinct type Key = u64 { typo }',
            'pub distinct type Key = u64 { wrap unwrap }', 'pub distinct type Key = u64 { wrap,',
            'distinct type = u32', 'distinct type Name u32', 'distinct type Key = [2]',
            'distinct type Key = u64 { wrap } fn broken( {}',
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

    def test_base_depth(self):
        source = 'distinct type Nest = ' + '[1]' * 24 + 'u8'
        run = self.parse_worker(source)
        self.assertEqual(run.returncode, 0, run.stderr)
        _, error = _flat_tree(source, run.stdout)
        self.assertEqual((error[0], int(error[2])), ('E003', source.index('u8')))
