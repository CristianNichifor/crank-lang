"""Source-backed affine array lengths and where conditions."""
import unittest

from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class LengthTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_comptime_example(self):
        source = (parser.ROOT / 'examples' / 'comptime.crk').read_text()
        self.assert_matches_frontend(source, steps=1500000)

    def test_normalization_and_signature_order(self):
        self.assert_matches_frontend(
            'type Row { items:[N + N - N]u8 } '
            'fn f(x:[(M + 1) * 2]Row) -> E![N + 0x10 - M]Row using IO '
            'where N + 1 <= 100, M < N { return x } '
            'fn g(){ let a: [2 * 1 + 1]u8 = [2 + 1]u8 {1, 2, 3} return a }', steps=500000)

    def test_diagnostics(self):
        for source in ('fn f(x:[N + ]u8) {}', 'fn f(x:[(N * 2]u8) {}', 'fn f(x:[N + 0b2]u8) {}',
                       'fn f(x:[9223372036854775808]u8) {}', 'fn f() where N <= {}',
                       'fn f() where N <= 3, {}', 'fn f(x:[N / 2 / 3]u8) {}',
                       'fn f(x:[(N - 3) * (M + 1)]u8) {}', 'fn f(x:[N % 2]u8) {}',
                       'fn f(x:[N % ]u8) {}'):
            with self.subTest(source=source):
                _, diagnostic = _python_tree(source)
                self.assertIsNotNone(diagnostic)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                tree, error = _flat_tree(source, run.stdout)
                self.assertIsNone(tree)
                self.assertEqual((error[0], int(error[2]), int(error[3])),
                                 (diagnostic.code, diagnostic.token.start, diagnostic.token.end))

    def test_expression_budget_counts_operands_and_operators(self):
        names = ' + '.join(['N'] * 32)
        # 64 literals, 63 additions and one unary minus.
        literals = '-' + ' + '.join(['1'] * 64)
        self.assert_matches_frontend(f'fn f(a:[{names}]u8, b:[{literals}]u8) {{}}', steps=500000)
        for expression, extra in ((names, 'M'), (literals, '1')):
            with self.subTest(expression=expression):
                source = f'fn f(a:[{expression} + {extra}]u8) {{}}'
                run = self.parse_worker(source, steps=500000)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual((error[0], int(error[2])), ('E900', source.rindex('+')))

    def test_cancellation_stays_unsupported_instead_of_invalid(self):
        for length in ('(N - N) * M', 'N * 0 * M'):
            with self.subTest(length=length):
                source = f'fn f(x:[{length}]u8) {{}}'
                _, diagnostic = _python_tree(source)
                self.assertIsNone(diagnostic)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual((error[0], int(error[2])), ('E900', source.rindex('*')))

    def test_bounded_shapes_and_conditions(self):
        for source, code, word in (
            ('fn f(x:[N * M]u8) {}', 'E180', '*'),
            ('pub fn f(x: mut [N*M]Token) {}', 'E180', '*'),
            ('export fn f(x: ref [N*M]u8) {}', 'E180', '*'),
            ('fn array()->[N*M]i32 { return 0 }', 'E180', '*'),
            ('type R { a: [N*M]u8 }', 'E180', '*'),
            ('fn f(x:[N / 2]u8) {}', 'E180', '/'),
            ('fn f(x:[N * 9223372036854775807 + 1]u8) {}', 'E900', '+'),
            ('fn f(x:[' + '(' * 24 + 'N' + ')' * 24 + ']u8) {}', 'E003', 'N'),
            ('fn f() where ' + 'N < 1, ' * 32 + 'last > 0 {}', 'E004', 'last'),
        ):
            with self.subTest(source=source):
                run = self.parse_worker(source, steps=500000)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                at = source.index(word)
                self.assertEqual((error[0], int(error[2]), int(error[3])), (code, at, at + len(word)))
