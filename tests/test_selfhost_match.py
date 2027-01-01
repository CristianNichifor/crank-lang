"""Source arms of Python's lowered literal matches in the bounded Crank parser."""
import unittest

from crank_lang.frontend.frontend import lex
from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class MatchTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_both_lexer_matches(self):
        lexer = (parser.ROOT / 'selfhost/lexer.crk').read_text()
        start = lexer.index('fn valid_byte(')
        stop = lexer.index('export fn lex(')
        byte = lexer.index('match byte {', stop)
        end = lexer.index('}', lexer.index('_ {}', byte) + 4)
        self.assert_matches_frontend(lexer[start:stop] + 'fn classify(){' + lexer[byte:end + 1] + '}',
                                     steps=1000000)

    def test_groups_ranges_text_and_wildcards(self):
        for body in ('match read(x) { -0xFF..= -3, 0b0, 4 { return 7 }, _ {} }',
                     '''match x { 'a'..='z', '\\n' { x += 1 } 0xFE {} }''',
                     'match x { true { match y { _ { return 1 } } } false { return 0 } }',
                     r'match y[1..3] { "a", "b\n" { emit(y) } _ { return } }',
                     'match x { _ {} }', 'match x { 1 {} }',
                     'match x { 1, // two\r\n 2.. // inclusive\r\n =3 {} }'):
            with self.subTest(body=body):
                self.assert_matches_frontend('fn f(){ ' + body + ' }')

    def test_bad_arm_diagnostics(self):
        for arms in ('1, _ {}', '_ {} 1 {}', '1..3 {}', '1..= {}', '1, {}',
                     '1.25 {}', '0xZZ {}', '-false {}', '1 {} E.V {}',
                     '"a" {} true {}', '"a"..="b" {}', r'"\q" {}', '1 { return 1 '):
            with self.subTest(arms=arms):
                source = 'fn f(){ match x { ' + arms + ' } }'
                self.assert_diagnostic(source)
        self.assert_diagnostic('fn f(){ match borrow x { 0 {} } }')

    def assert_diagnostic(self, source):
        _, diagnostic = _python_tree(source)
        self.assertIsNotNone(diagnostic)
        run = self.parse_worker(source)
        self.assertEqual(run.returncode, 0, run.stderr)
        _, error = _flat_tree(source, run.stdout)
        self.assertEqual(error[0], diagnostic.code)
        token = diagnostic.token
        tokens, _ = lex(source)
        self.assertEqual(tuple(map(int, error[1:])), (tokens.index(token), token.start, token.end,
                                                      token.line, token.col))

    def test_variant_match_remains_outside_slice(self):
        source = 'fn f(){ match x { Foo.Bar {} } }'
        run = self.parse_worker(source)
        self.assertEqual(run.returncode, 0, run.stderr)
        _, error = _flat_tree(source, run.stdout)
        self.assertEqual(error[0], 'E900')
        self.assertEqual(int(error[2]), source.index('Foo'))
