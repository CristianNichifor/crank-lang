"""Storage element types and applied match owners in the bounded parser."""
import unittest

from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class StorageTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_storage_spans_and_locals(self):
        for source in (
            'fn f(x: ref Buffer(u8))->E!Buffer(Item) { let bytes: Buffer(u8) = copy() return move bytes }',
            'type Items { data: Slab(Pair(u8, Item)), key: Id(Item) }',
            'fn take(items: mut Slab(Item), id: Id(Item)) { mut b: Buffer([]u8) = alloc() }',
            'fn f(x: Buffer(Buffer(T))) -> []Buffer(T) {}',
        ):
            with self.subTest(source=source):
                self.assert_matches_frontend(source)

    def test_applied_variant_owners(self):
        source = (parser.ROOT / 'examples' / 'generic-data.crk').read_text()
        self.assert_matches_frontend('fn f(){' + source[source.index('match borrow'):], steps=500000)
        self.assert_matches_frontend('fn f(){ match x { m.E(A, Box(T)).Left(n) { return n } '
                                     'm.E(A, Box(T)).Right {} _ {} } }')

    def test_generic_storage_and_function_parameter_in_constrained_function(self):
        self.assert_matches_frontend(
            'type Box(comptime T: Type) { value: T }\n'
            'fn wrap(comptime N: usize, input: [2 * N + 1]i32, step: fn(i32) -> i32) '
            '-> Box(i32) where N <= 100 { return Box(i32) { value: step(input[0]) } }')

    def test_missing_and_excess_type_arguments(self):
        for annotation in ('Buffer', 'Buffer()', 'Slab(T, U)', 'Id(,)', 'Buffer(Thing.)'):
            source = 'fn f(x:' + annotation + ') {}'
            with self.subTest(annotation=annotation):
                _, diagnostic = _python_tree(source)
                self.assertIsNotNone(diagnostic)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual((error[0], int(error[2]), int(error[3])),
                                 (diagnostic.code, diagnostic.token.start, diagnostic.token.end))
