"""Source-backed failure statements and Python's synthetic return-call tree."""
import unittest

from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class FailTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_lexer_input_guards_and_same_line_operand(self):
        source = (parser.ROOT / 'selfhost' / 'lexer.crk').read_text()
        guards = source[source.index('export fn lex('):source.index('mut tokens =')]
        self.assertIn('fail LexerError.', guards)
        self.assert_matches_frontend(guards + '}', steps=500000)
        self.assert_matches_frontend('fn f(){ if bad {fail why;} else {fail make_error(x + 1)} '
                                     'return // newline ends the bare return\r\n fail (io.End) }')

    def test_fail_must_have_a_value_on_its_line(self):
        for suffix in ('fail', 'fail }', 'fail; }', 'fail\n E.Bad }', 'fail // why\r\n E.Bad }',
                       'return fail E.Bad }', 'fail E. }', 'fail 0b2 }'):
            with self.subTest(suffix=suffix):
                source = 'fn f(){ ' + suffix
                _, diagnostic = _python_tree(source)
                self.assertIsNotNone(diagnostic)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                tree, error = _flat_tree(source, run.stdout)
                self.assertIsNone(tree)
                self.assertEqual((error[0], int(error[2]), int(error[3])),
                                 (diagnostic.code, diagnostic.token.start, diagnostic.token.end))

    def test_the_operand_counts_towards_the_expression_depth_limit(self):
        source = 'fn f(){' + 'if ok {' * 22 + 'fail (why)' + '}' * 23
        run = self.parse_worker(source, steps=500000)
        self.assertEqual(run.returncode, 0, run.stderr)
        _, error = _flat_tree(source, run.stdout)
        self.assertEqual((error[0], int(error[2])), ('E003', source.index('why')))
