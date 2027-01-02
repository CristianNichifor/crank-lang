"""Error declaration parity for the source-backed Crank parser."""
import unittest

from crank_lang.frontend.frontend import Parser, lex
from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class ErrorDeclarationTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_actual_prototype_headers(self):
        for path in sorted((parser.ROOT / 'selfhost').glob('*.crk')):
            with self.subTest(path=path):
                source = path.read_text(encoding="utf-8")
                # The resolver reuses ExtractError and opens with a record.
                # Use declaration boundaries so comments, quoted braces and
                # nested payloads do not change where the header ends.
                frontend = Parser(source)
                items = dict(declarations=[], constants={}, aliases={})
                frontend.program(item_docs=items)
                self.assertFalse(frontend.diagnostics)
                starts = [token.start for token, kind, _ in items["declarations"]
                          if kind not in ("module", "import")]
                self.assertTrue(starts)
                end = starts[1] if len(starts) > 1 else len(source)
                self.assertRegex(source[starts[0]:end], r"^(?:pub\s+)?(?:error|type)\s")
                self.assert_matches_frontend(source[:end])

    def test_error_variants_and_includes(self):
        for source in (
            'pub // visible\r\nerror Load { include mem . Error, include Other; Empty Bad = "bad" }',
            'error E {include\nEmpty} error F { include = "variant", include E,; } fn f() {}',
            r'error Parse { Quote = "\"", Slash = "\\", Newline = "\n", Blank = "", Code = "\u0041" }',
            'error A { Same } error B { Same } type T { a:i32 }',
        ):
            with self.subTest(source=source):
                self.assert_matches_frontend(source)

    def test_named_error_payloads_keep_fields_and_messages(self):
        for source in (
            'pub error Parse { Bad { at:u8 } }',
            'type Frame { id: usize } error Stop { include io.Error, '
            'Token { wanted: tokens.Kind } = "a token is missing", '
            'Other { frame: Frame, offset: usize }, TooDeep = "too deep" } '
            'fn expect(wanted:tokens.Kind) -> Stop!void { fail Stop.Token { wanted } }',
            'error Read { Missing { path: str } = "é", Empty } '
            'enum Result { Value { data: []u8 }, Done }',
        ):
            with self.subTest(source=source):
                self.assert_matches_frontend(source, steps=500000)

    def test_error_diagnostic_location(self):
        for source in (
            'error E { Bad {} }', 'error E { Bad { private x: u8 } }',
            'error E { Bad { at: usize } = "E.Empty", Empty }',
            'pub error Empty {}', 'error E { A, A }', 'error E { A(u8) }',
            'error E { A, B = "E.A" }', 'error E { B = "E.A", A }',
            r'error E { A = "x", B = "\u0078" }',
            'error E { include mem. }', 'error E { include X,\r\n bad = }',
            'error E { include X', 'error E { Bad = 7 }', r'error E { Bad = "\q" }',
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
