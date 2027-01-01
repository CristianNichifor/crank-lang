"""Function result and context syntax in the bounded Crank parser."""
import unittest

from crank_lang.frontend.frontend import lex
from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class ResultTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_driver_signatures_and_body_boundary(self):
        for file in ('driver.crk', 'parser-driver.crk'):
            with self.subTest(file=file):
                source = (parser.ROOT / 'selfhost' / file).read_text()
                body = source.index('{', source.index('fn drive(')) + 1
                self.assert_matches_frontend(source[:body] + '}')
                probe = source[:body] + ' mut heap = system_allocator() }'
                run = self.parse_worker(probe)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(probe, run.stdout)
                self.assertEqual(error[0], 'E900')
                self.assertEqual(tuple(map(int, error[2:4])), (body + 1, body + 4))

    def test_return_and_using_metadata(self):
        for source in (
            'fn drive() using IO { return } fn plain()->void using IO {}',
            'fn f(x:i16)->io . Error ! i16 using IO { let y = x return y }',
            'fn f()->E!void // context\r\n using // name\r\n IO {}',
            'fn f()->ParserError!ParseResult {} fn g()->ParseResult {}',
            'fn f()->LexerError!owned_list.List(Token) using IO {}',
            'fn f()->E!io.Error!Pair(A, Box(B)) { return make() }',
            'fn f()->Error!u16 { return 1 } fn g()->bool {return true}',
        ):
            with self.subTest(source=source):
                self.assert_matches_frontend(source)

    def test_error_prefixes_share_the_type_depth_limit(self):
        prefix = 'fn f()->' + 'E!' * 23
        self.assert_matches_frontend(prefix + 'u32 {}')
        source = prefix + 'E!u32 {}'
        run = self.parse_worker(source)
        self.assertEqual(run.returncode, 0, run.stderr)
        _, error = _flat_tree(source, run.stdout)
        self.assertEqual(error[0], 'E003')
        start = source.index('u32')
        self.assertEqual(tuple(map(int, error[2:])), (start, start + 3, 1, start + 1))

    def test_first_signature_fault(self):
        for source in (
            'fn f()->!i32 {}', 'fn f()->E! !void {}', 'fn f()->E! {}',
            'fn f()->io. !i32 {}', 'fn f()->E!fail {}', 'fn f()->E!void using',
            'fn f()->E!void using fail {}', 'fn f() using IO using IO {}',
            'fn f() using A.B {}',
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
