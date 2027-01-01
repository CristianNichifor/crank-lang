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
                self.assert_matches_frontend(probe)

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

    def test_map_borrowing_functions_and_iterator_methods(self):
        source = (parser.ROOT / 'core/map.crk').read_text()
        for name in ('get', 'get_or_add'):
            with self.subTest(name=name):
                start = source.index('export fn ' + name + '(')
                end = source.index('\n}', start) + 2
                self.assert_matches_frontend(source[start:end], steps=1000000)
        methods = [line.strip() for line in source.splitlines() if line.strip().startswith('fn item(')
                   and ('-> ref ' in line or '-> mut ' in line)]
        self.assertEqual(len(methods), 2)
        for method in methods:
            with self.subTest(method=method):
                self.assert_matches_frontend(method)

    def test_result_modes_in_signatures(self):
        for source in (
            'fn f(x: mut V) -> Error!mut V { return mut x }',
            'fn f(x: ref V) -> Error!ref V { return ref x }',
            'fn f() -> ref []u8 using IO {} fn g() -> io.Error!mut i32 {}',
            'fn f() -> mut // type\n m.Entry(V) {} fn g() -> ref E!ref u32 {}',
            'fn f() -> mut E!T {} fn g() -> E!F!ref T {}',
            'trait Mut { type Item fn item(self: mut Self) -> mut Item }',
        ):
            with self.subTest(source=source):
                self.assert_matches_frontend(source)

    def test_result_mode_limit_and_missing_targets(self):
        prefix = 'fn f() -> E!' + 'ref ' * 22
        self.assert_matches_frontend(prefix + 'u32 {}')
        source = prefix + 'ref u32 {}'
        run = self.parse_worker(source)
        self.assertEqual(run.returncode, 0, run.stderr)
        _, error = _flat_tree(source, run.stdout)
        self.assertEqual((error[0], int(error[2])), ('E003', source.index('u32')))
        for result in ('ref', 'mut', 'E!mut', 'E!ref', 'mut !T', 'ref !T'):
            with self.subTest(result=result):
                source = 'fn f() -> ' + result + ' {}'
                _, diagnostic = _python_tree(source)
                self.assertIsNotNone(diagnostic)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                token = diagnostic.token
                self.assertEqual((error[0], *map(int, error[2:])),
                                 (diagnostic.code, token.start, token.end, token.line, token.col))
