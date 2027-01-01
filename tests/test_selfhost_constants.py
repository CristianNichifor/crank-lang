"""Source-level module constants and package visibility in the bounded parser."""
import unittest

from crank_lang.frontend.frontend import lex
from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class ConstantTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_constant_uses_survive_frontend_folding(self):
        source = 'fn get()->i32 { return LATER } const LATER:i32 = -1; pub const LIMIT:i32 = LATER + 3'
        self.assert_matches_frontend(source)
        tree, _ = _python_tree(source)
        function, later, limit = tree[4]
        self.assertEqual(function[4][0][4][0][2], 'LATER')
        self.assertEqual(later[2], ('LATER', 0, 'i32'))
        self.assertEqual(limit[2], ('LIMIT', 1, 'i32'))

    def test_enum_payload_constructor_is_a_legal_initializer(self):
        self.assert_matches_frontend('enum Choice { Some(u8) } const X: Choice = Choice.Some(1)')

    def test_package_visibility(self):
        self.assert_matches_frontend(
            'pub(package) const A: []u8 = "yes" pub(package) trait T {} '
            'pub(package) context C { field:i32 } pub(package) enum E { A } '
            'pub(package) type X {} pub(package) error Error { Bad } '
            'pub(package) fn get()->i32 { return 1 }')

    def test_first_fault(self):
        for source in ('const Bad = 7', 'const A:u32 = ', 'pub(pack) const N:i32 = 1',
                       'pub(package type X {}', 'const A: i32 = seven()', 'const B: []u8 = -"a"',
                       'const C: bool = -true', 'const A:i32=seven() fn bad( {}'):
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
