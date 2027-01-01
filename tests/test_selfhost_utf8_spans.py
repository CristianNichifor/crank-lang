"""Lossless offsets for the self-hosted parser's UTF-8 comments and literals."""
import unittest

from crank_lang.frontend.frontend import lex
from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import ByteSpans, _flat_tree, _python_tree


class CommentSpansTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker

    def test_lossless_byte_ranges_and_scalar_columns(self):
        for source in ('// ascii\nfn f(){}', '// é – 🌱\r\nfn f(){} // e\u0301'):
            with self.subTest(source=source):
                tokens, diagnostics = lex(source)
                self.assertFalse(diagnostics)
                spans = ByteSpans(source)
                for token in tokens:
                    start, end, line, col = spans(token)
                    self.assertEqual(start, len(source[:token.start].encode()))
                    self.assertEqual(end, len(source[:token.end].encode()))
                    self.assertEqual((line, col), (token.line, token.col))
                self.assertEqual(spans(tokens[-1])[-1], len(source.split('\n')[-1]) + 1)

    def test_multibyte_comment_precedes_patterns_and_catch_binding(self):
        source = ('// The allowed non-ASCII lead ranges are C2–DF, E0–EF and F0–F4.\n'
                  'fn f(x:i32){ // é 🌱\r\n'
                  'match x { -3..=4 { let y = read() catch |e| { fail e } } _ {} } }')
        expected, diagnostic = _python_tree(source)
        self.assertIsNone(diagnostic)
        run = self.parse_worker(source.encode(), steps=500000)
        self.assertEqual(run.returncode, 0, run.stderr)
        actual, error = _flat_tree(source, run.stdout)
        self.assertIsNone(error)
        self.assertEqual(actual, expected)
        self.assertEqual(actual[1][2:4], (source.encode().index(b'fn'), source.encode().index(b'fn') + 2))

    def test_alias_ranges_survive_interleaved_comments_and_forward_uses(self):
        source = ('// π\r\nfn copy(x: Row) -> Row { let y: Row = x return y }\n'
                  'pub(package) type Row = // 2–4 bytes\n[SIZE]u8\n'
                  'const SIZE: usize = 4 // 🌱')
        data = source.encode()
        expected, diagnostic = _python_tree(source)
        self.assertIsNone(diagnostic)
        run = self.parse_worker(data, steps=500000)
        self.assertEqual(run.returncode, 0, run.stderr)
        actual, error = _flat_tree(source, run.stdout)
        self.assertIsNone(error)
        self.assertEqual(actual, expected)
        alias = actual[-1][1]
        self.assertEqual(alias[0], 'type_alias')
        self.assertEqual(alias[2], ('Row', 2, '[SIZE]u8'))
        self.assertEqual(alias[1][2:4], (data.index(b'type'), data.index(b'type') + 4))

    def test_syntax_diagnostic_uses_bytes_and_scalar_column_at_eof(self):
        for source in ('// é\r\nfn f() { let x = }', 'fn f() { // π–🌱'):
            with self.subTest(source=source):
                tokens, _ = lex(source)
                _, diagnostic = _python_tree(source)
                self.assertIsNotNone(diagnostic)
                run = self.parse_worker(source.encode())
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual(error[0], diagnostic.code)
                token = diagnostic.token
                self.assertEqual(int(error[1]), tokens.index(token))
                self.assertEqual(list(map(int, error[2:])), ByteSpans(source)(token))

    def test_error_union_after_multibyte_message_and_escaped_nul(self):
        source = (r'error Read { Missing = "é\0🙂" }' '\n'
                  'fn describe(result: Read!void) -> str { '
                  'result catch |why| { return "空" }\nreturn "ok" }')
        data = source.encode()
        expected, diagnostic = _python_tree(source)
        self.assertIsNone(diagnostic)
        run = self.parse_worker(data, steps=500000)
        self.assertEqual(run.returncode, 0, run.stderr)
        actual, error = _flat_tree(source, run.stdout)
        self.assertIsNone(error)
        self.assertEqual(actual, expected)
        self.assertEqual(actual[-1][1][1][2:4], (data.index(b'fn'), data.index(b'fn') + 2))
