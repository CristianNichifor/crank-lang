"""Cast and bitwise precedence in the bounded Crank parser."""
import unittest

from crank_lang.frontend.frontend import lex
from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class CastTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_parser_keyword_packing_function(self):
        source = (parser.ROOT / 'selfhost' / 'parser.crk').read_text()
        start = source.index('fn spelling(')
        self.assert_matches_frontend(source[start:source.index('fn is_text(', start)], steps=500000)

    def test_cast_and_bitwise_precedence(self):
        for expr in (
            'a or b and c == d < e | f ^ g & h << i + j * ~k as u64',
            'a | b ^ c & d >> e - f % g != h >= i and j or k',
            'a << b >> c << d | e | f',
            '-a as i32 as i64 * ~b as i64',
            'ref as usize + try a.b(data[0]) as usize',
            'a as // cast\r\n m.Type',
            '(x as []m.Pair(u8, Token))[i].byte as u32',
        ):
            with self.subTest(expr=expr):
                self.assert_matches_frontend('fn f(){ return ' + expr + ' }')

    def test_first_fault_matches_frontend(self):
        for expr in ('v as', 'v as fail', 'v as m.', 'v as !u8', 'v as Pair(u8,)', 'x <<', '~'):
            with self.subTest(expr=expr):
                source = 'fn f(){ return ' + expr + ' }'
                _, diagnostic = _python_tree(source)
                token = diagnostic.token
                tokens, _ = lex(source)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual(error[0], diagnostic.code)
                self.assertEqual(tuple(map(int, error[1:])),
                                 (tokens.index(token), token.start, token.end, token.line, token.col))

    def test_record_argument_is_unsupported_at_the_constructor(self):
        source = 'fn f(){ if Ready { consume(Node, Node { kind: 1 }) } }'
        run = self.parse_worker(source)
        self.assertEqual(run.returncode, 0, run.stderr)
        _, error = _flat_tree(source, run.stdout)
        self.assertEqual(error[0], 'E900')
        start = source.index('Node {')
        self.assertEqual(tuple(map(int, error[2:4])), (start, start + 4))
