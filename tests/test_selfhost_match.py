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

    def test_variant_match_and_borrowed_wildcard(self):
        source = (parser.ROOT / 'examples/direct-aggregates.crk').read_text()
        self.assert_matches_frontend(source[source.index('fn read_choice('):source.index('export extern "C" fn choices')])
        for body in ('match borrow x { pkg.Choice.Some(a) { use(a) }, Choice.Nil {}, _ { return 1 } };',
                     'match x {} match borrow y {}',
                     'match get(x) { E.A { match y { 0 {} } } E.B(_) { return 1 } }',
                     'match x { pkg // path\n . Foo . Bar(n) { return n }, _ {} }'):
            with self.subTest(body=body):
                self.assert_matches_frontend('fn f(){ ' + body + ' }')

    def test_variant_diagnostics(self):
        for arms in ('E.A {} 1 {}', 'E.A {} _ {} E.B {}', 'E. {}', 'E.A() {}',
                     'E.A(error) {}', 'E.A(a {}', 'E.A {} true {}', 'E.A {'):
            with self.subTest(arms=arms):
                self.assert_diagnostic('fn f(){ match x { ' + arms + ' } }')

    def test_type_checker_statement_resolution(self):
        source = (parser.ROOT / 'applications/type_checker/checker/resolve.crk').read_text()
        self.assert_matches_frontend(source[source.index('fn statement('):source.index('fn variant(')],
                                     steps=1000000)

    def test_named_variant_fields(self):
        for arms in ('T.One { key: x, value, ignored: _, } { return x } _ {}',
                     'ns.T(K).A { x } {} T.B {} T.C {} {}',
                     'E.A { one // field\n : alias } { return alias } E.B { return 1 }',
                     'E.A { x: _ } { let Pair { a, b } = pair }'):
            with self.subTest(arms=arms):
                self.assert_matches_frontend('fn f(){ match borrow x { ' + arms + ' } }')

    def test_named_variant_diagnostics(self):
        for arms in ('E.A { x, x: y } {}', 'E.A { _ } {}', 'E.A { a: } {}',
                     'E.A { key: B.X } {}', 'E.A { key: B(x) } {}',
                     'E.A { x, y { item } } {}', 'E.A { x, y }'):
            with self.subTest(arms=arms):
                self.assert_diagnostic('fn f(){ match x { ' + arms + ' } }')

    def test_shared_unit_arms(self):
        for arms in ('E.A, E.B {}', 'tokens.Kind.Name, tokens // hi\n .Kind.TypeName, tokens.Kind.Int { return 1 } _ {}'):
            self.assert_matches_frontend('fn f(){ match found { ' + arms + ' } }')
        for arms in ('E.A, F.B {}', 'E.A, _ {}', 'm.E.A, m.F.B {}', 'E.A, {}'):
            self.assert_diagnostic('fn f(){ match found { ' + arms + ' } }')

    def test_shared_match_error_spans(self):
        for case in ('match-shared-nested', 'match-shared-wildcard', 'match-text-as-value'):
            with self.subTest(case=case):
                self.assert_diagnostic((parser.ROOT / 'tests/reject' / (case + '.crk')).read_text())
        for arms in ('E.A(F.B(G.C(x))), E.B {}', 'E.A, E.B(F.C { key }) {}',
                     'E.A { x: y }, // note\n _ {}', 'E.A(F.B(x), E.B {}'):
            with self.subTest(arms=arms):
                self.assert_diagnostic('fn f(){ match found { ' + arms + ' } }')

    def test_unsupported_variant_patterns(self):
        for arms in ('E.A(F.B(x)) {}', 'E.A, E.B(x) {}', 'E.A { x: y }, E.B {}', 'E(T).A, E(T).B {}'):
            with self.subTest(arms=arms):
                source = 'fn f(){ match x { ' + arms + ' } }'
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual(error[0], 'E900')
