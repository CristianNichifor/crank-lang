"""Source-backed trait declarations in the bounded Crank parser."""
import unittest

from crank_lang.frontend.frontend import lex
from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class TraitTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_core_number_and_sort_traits(self):
        for module in ('number', 'sort', 'parse', 'format'):
            source = (parser.ROOT / 'core' / (module + '.crk')).read_text()
            start = source.index('pub trait ')
            with self.subTest(module=module):
                self.assert_matches_frontend(source[start:source.index('}', start) + 1])

    def test_signatures_defaults_and_associated_types(self):
        for source in (
            'trait Marker {} pub trait Named: base.Marker + Equal { fn name(self: ref Self) -> str; }',
            'trait Source { type Item; fn read(self: mut Self) -> IO!Item type Count fn size() -> Count }',
            'trait Method { fn f(comptime T: Type, x:T) -> T where T: Equal { return x } fn g() {} }',
            'pub trait Visit { fn done() fn size() -> i32 { return 1 } } fn f() {}',
            'trait Empty: data.Empty {} type Pair { n: i32 } impl Equal for Pair from fields',
        ):
            with self.subTest(source=source):
                self.assert_matches_frontend(source)

    def test_trait_faults(self):
        for source in (
            'trait T(comptime A: Type) {}', 'trait T: ns. {}', 'trait T { pub fn f() }',
            'trait T { type }', 'trait T { fn f(x:) }', 'trait T { fn f()',
            'trait T { fn g() fn g() }', 'pub trait A {} trait A {}', 'trait T: X + T {}',
            'trait T { fn f() where U: Equal }', 'trait T { fn g() fn g() } fn bad( {}',
        ):
            with self.subTest(source=source):
                _, diagnostic = _python_tree(source)
                token = diagnostic.token
                tokens, _ = lex(source)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual(error[0], diagnostic.code)
                self.assertEqual(tuple(map(int, error[1:])),
                                 (tokens.index(token), token.start, token.end, token.line, token.col))

    def test_limits(self):
        for source, marker in (
            ('trait T: ' + 'X + ' * 32 + 'Extra {}', 'Extra'),
            ('trait T { ' + 'type Item; ' * 256 + 'fn extra() }', 'fn'),
        ):
            with self.subTest(marker=marker):
                run = self.parse_worker(source, steps=2000000, timeout=60)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual((error[0], int(error[2])), ('E004', source.index(marker)))
