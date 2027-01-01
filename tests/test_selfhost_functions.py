"""Public function and read-only parameter parity in the bounded parser."""
import unittest

from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class FunctionTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_lexer_through_token_accessors_and_scalar_helpers(self):
        source = (parser.ROOT / 'selfhost' / 'lexer.crk').read_text()
        prefix, boundary, _ = source.partition('fn valid_byte(')
        self.assertTrue(boundary)
        self.assertIn('export fn kind_code(', prefix)
        self.assertIn('fn has(data: []u8', prefix)
        self.assert_matches_frontend(prefix, steps=2000000)

    def test_visibility_and_parameter_modes(self):
        self.assert_matches_frontend(
            'export // trivia\n fn f(x: ref // comment\n m.Pair(i32, Token), y: ref u8,) {return x.a}'
            ' pub fn g(x: Token, y: u8) {} fn h(z: ref Token) {}', steps=500000)

    def test_malformed_headers_match_frontend(self):
        for source in ('pub fn () {}', 'export fn f(x:ref) {}', 'fn f(x:ref m.) {}',
                       'fn f(error:i32) {}', 'export fn f(x:ref T y:u8) {}'):
            with self.subTest(source=source):
                _, diagnostic = _python_tree(source)
                self.assertIsNotNone(diagnostic)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual((error[0], int(error[2]), int(error[3])),
                                 (diagnostic.code, diagnostic.token.start, diagnostic.token.end))

    def test_unsupported_headers_do_not_lose_modifiers(self):
        for source, token in (('export extern "C" fn f();', ';'),
                              ('pub fn f(x: mut [N*M]Token) {}', '*'),
                              ('export fn f(x: ref [N*M]u8) {}', '*'),
                              ('fn f(x: ref Buffer(own u8)) {}', 'own'),
                              ('fn f(x: Error!dyn View) {}', 'dyn')):
            with self.subTest(source=source):
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual((error[0], int(error[2])), ('E900', source.index(token)))
