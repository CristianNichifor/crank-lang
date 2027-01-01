"""Compile-time function parameters and C exports in the bounded parser."""
import unittest

from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class ComptimeTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_direct_scalar_functions(self):
        source = (parser.ROOT / 'examples' / 'direct-scalar.crk').read_text()
        functions, boundary, _ = source.partition('test "')
        self.assertTrue(boundary)
        self.assertIn('export extern "C" fn factorial', functions)
        self.assertIn('comptime T: Type', functions)
        self.assert_matches_frontend(functions, steps=2000000)

    def test_parameter_flags_and_export_trivia(self):
        self.assert_matches_frontend(
            'fn first(comptime // type\r\n T:Type, comptime N:usize, data:ref []T,) -> T {return data[N]} '
            'export // ABI\n extern "C" // keyword\n fn initial() -> i32 {return first(i32, 0, items)} '
            'pub fn field(x:mut Row) { x.id = 1 }', steps=500000)

    def test_bad_function_headers(self):
        for source in ('fn f(comptime : Type) {}', 'fn f(comptime T Type) {}',
                       'fn f(comptime error: Type) {}', 'export extern "Rust" fn f() {}',
                       'export extern C fn f() {}', 'export extern "C" f() {}',
                       'export extern "C" fn f(n:i32, ..) {}',
                       'extern "C" fn f(// header\n ...) -> i32;',
                       (parser.ROOT / 'tests/reject/c-variadic.crk').read_text()):
            with self.subTest(source=source):
                _, diagnostic = _python_tree(source)
                self.assertIsNotNone(diagnostic)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                tree, error = _flat_tree(source, run.stdout)
                self.assertIsNone(tree)
                self.assertEqual((error[0], int(error[2]), int(error[3])),
                                 (diagnostic.code, diagnostic.token.start, diagnostic.token.end))

    def test_foreign_imports_are_never_treated_as_exported_definitions(self):
        for source, token in (('extern "C" fn f();', 'extern'), ('pub extern "C" fn f() {}', 'pub'),
                              ('export extern "C" allocator custom;', 'allocator')):
            with self.subTest(source=source):
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual((error[0], int(error[2])), ('E900', source.index(token)))
