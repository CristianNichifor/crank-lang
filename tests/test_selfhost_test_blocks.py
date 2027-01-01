"""Bounded parser test declarations and trap expectations."""
import unittest

from crank_lang.frontend.frontend import PORTABLE_TRAPS
from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class TestBlockTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_array_context_and_generic_call_in_export(self):
        self.assert_matches_frontend(
            'context Counter { count: mut i32 }\n'
            'fn identity(comptime T: Type, x: T) -> T { return x }\n'
            'fn read() -> i32 using Counter { return context.count }\n'
            'export extern "C" fn total() -> i32 { '
            'let values = [2]i32 { 3, 5 } '
            'with Counter = Counter { count: identity(i32, values[0]) } { '
            'return read() + values[1] } }\n'
            'test "array sum" { assert_equal(total(), 8) }')

    def test_examples_keep_test_bodies_and_order(self):
        for name in ('direct-scalar', 'direct-capabilities'):
            source = (parser.ROOT / 'examples' / (name + '.crk')).read_text()
            self.assert_matches_frontend(source[source.index('test "'):])

    def test_labels_host_parameters_and_trap_names(self):
        self.assert_matches_frontend(
            r'test "quoted \"label\"" (host: core_host.Host,) { try setup(host) } '
            'test "empty" () {} ' +
            ' '.join(f'test "case" traps {name} {{}}' for name in PORTABLE_TRAPS))

    def test_malformed_headers_match_diagnostic(self):
        for source in ('test missing {}', 'test "x" (host Host) {}',
                       'test "x" traps unknown {}', 'test "x" traps {}',
                       'test "x" { assert(1 + ) }'):
            with self.subTest(source=source):
                _, diagnostic = _python_tree(source)
                self.assertIsNotNone(diagnostic)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual((error[0], int(error[2]), int(error[3])),
                                 (diagnostic.code, diagnostic.token.start, diagnostic.token.end))
