"""Local implementation checks before module resolution in the bounded parser."""
import unittest

from crank_lang.frontend.frontend import lex
from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class LocalTraitTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def assert_error(self, source, code):
        _, diagnostic = _python_tree(source)
        self.assertEqual(diagnostic.code, code)
        token = diagnostic.token
        tokens, _ = lex(source)
        run = self.parse_worker(source)
        self.assertEqual(run.returncode, 0, run.stderr)
        _, error = _flat_tree(source, run.stdout)
        self.assertEqual(error[0], code)
        self.assertEqual(tuple(map(int, error[1:])),
                         (tokens.index(token), token.start, token.end, token.line, token.col))

    def test_survey_rejections(self):
        for case in ('trait-default-missing-required', 'trait-extra-method', 'trait-missing-method',
                     'trait-receiver-mode-mismatch', 'trait-signature-mismatch'):
            with self.subTest(case=case):
                source = (parser.ROOT / 'tests/reject' / (case + '.crk')).read_text()
                self.assert_error(source, 'E221' if case.endswith('mismatch') else 'E222')

    def test_local_type_and_parameter_checks(self):
        for source in (
            'trait T { fn f() } impl T for U { fn f(x:i32) {} }',
            'trait T { fn f(x:i32) } impl T for U { fn f(y:u32) {} }',
            'trait T { fn f(x:Type) } impl T for U { fn f(comptime x:Type) {} }',
            'trait T { fn f() using Host } impl T for U { fn f() {} }',
            'type A {} type B {} trait T { fn f(x:Self) } impl T for A { fn f(y:B) {} }',
            'trait T { type Item fn f(x:Item) -> Item } impl T for U { fn f(y:i32) -> u32 {} }',
            'trait T { type Item fn f() -> Item fn g(x:Item) } impl T for U { fn f() -> i32 {} fn g(x:u32) {} }',
        ):
            with self.subTest(source=source):
                self.assert_error(source, 'E221')

    def test_membership_precedes_signature(self):
        for source in (
            'trait T { fn a() fn b() } impl T for Z { fn a(x:u8) {} }',
            'trait T { fn a() fn b() } impl T for Z { fn a(x:u8) {} fn c() {} }',
            'trait T { fn a() } impl T for Z { fn a(x:u8) {} fn a() {} }',
            'impl T for Z {} trait T { fn a() }',
        ):
            with self.subTest(source=source):
                self.assert_error(source, 'E222')

    def test_valid_local_and_external_contracts(self):
        for source in (
            'trait T { fn f() {} } impl T for Z {}',
            'trait T { fn f() } impl other.T for Z { fn g() {} }',
            'trait T { fn f(x:ref Self) -> Self } impl T for i32 { fn f(y:ref i32) -> i32 { return y } }',
            'type A {} impl T for A { fn f(y:ref A) -> Self { return y } } trait T { fn f(x:ref Self) -> A }',
            'trait T { type Item fn f(x:Item) -> Item } impl T for U { fn f(y:i32) -> i32 {return y} }',
            'trait T { fn f(x:Count) } type Count = i32 impl T for U { fn f(y:i32) {} }',
            'trait T { fn f(x:lib.Item) } impl T for pkg.Z { fn f(y:lib.Item) {} }',
            'trait T { fn f(x:ref Self) } impl(comptime A: Type) T for Box(A) { fn f(y:ref Box(A)) {} }',
        ):
            with self.subTest(source=source):
                self.assert_matches_frontend(source)
