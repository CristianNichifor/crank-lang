"""Noncapturing function type annotations in the bounded parser."""
import unittest

from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class FunctionTypeTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_function_values_example(self):
        self.assert_matches_frontend(
            (parser.ROOT / 'examples/function-values.crk').read_text(), steps=2000000)

    def test_nested_function_types_and_implicit_void(self):
        for source in (
            'fn run(f: fn(), g: fn(i32, fn() -> void) -> []u8) -> fn() -> void { return f }',
            'type Table { ops: []fn(i32) -> i32, nested: Pair(fn(), fn() -> void) }',
            'fn choose(f: fn(i32) -> i32) -> Error!fn(i32) -> i32 { '
            'mut g: fn // note\n (i32) -> i32 = f; return g as fn(i32) -> i32 }',
            'enum Call { Fn(fn() -> fn(u8) -> bool) }',
        ):
            with self.subTest(source=source):
                self.assert_matches_frontend(source)

    def test_partition_point_borrows_callback_and_argument(self):
        source = (parser.ROOT / 'core/search.crk').read_text()
        self.assert_matches_frontend(source[source.index('pub fn partition_point('):], steps=500000)

    def test_owned_and_fallible_signatures(self):
        for source in (
            'fn checked(space: mut Arena, limit: i32) -> Error!own fn(i32) -> Error!i32 {}',
            'type Handler { run: own fn(i32) -> i32 } fn apply(f: ref own fn(i32) -> i32, x: i32) -> i32 { return f(x) }',
            'fn total(weight: ref fn(Point) -> io.Error!i64) -> Error!i64 { return try weight(p) }',
            'fn f(){ let g: own // capture\n fn(E!void) -> own fn() -> void = move cb }',
            'enum Handler { Run(own fn(fn() -> E!void) -> T!U!i32) }',
        ):
            with self.subTest(source=source):
                self.assert_matches_frontend(source)

    def test_malformed_function_types(self):
        for annotation in ('fn', 'fn(u8,)', 'fn(', 'fn(a:i32)', 'fn() ->', 'fn(u8 i32)',
                           'own fn(i32,)', 'fn() -> Error!', 'fn() -> !i32', 'fn(io.Error!)'):
            with self.subTest(annotation=annotation):
                source = 'type T { f: ' + annotation + ' }'
                _, diagnostic = _python_tree(source)
                self.assertIsNotNone(diagnostic)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                token = diagnostic.token
                self.assertEqual((error[0], *map(int, error[2:])),
                                 (diagnostic.code, token.start, token.end, token.line, token.col))

    def test_function_type_limits(self):
        for annotation, expected, marker in (
            ('fn() -> ' * 24 + 'i32', 'E003', 'i32'),
            ('fn(' + 'u8,' * 256 + 'i32)', 'E004', 'i32'),
            ('fn() -> ' + 'E!' * 23 + 'i32', 'E003', 'i32'),
            ('own u8', 'E900', 'own'),
        ):
            with self.subTest(expected=expected, marker=marker):
                source = 'type T { f: ' + annotation + ' }'
                run = self.parse_worker(source, steps=1000000)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual((error[0], int(error[2])), (expected, source.index(marker)))
