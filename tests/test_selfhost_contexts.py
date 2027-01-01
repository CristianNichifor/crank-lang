"""Capability block and standalone try syntax from the two self-host drivers."""
import unittest

from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class ContextTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_driver_entry_points(self):
        for file in ('driver.crk', 'parser-driver.crk'):
            with self.subTest(file=file):
                source = (parser.ROOT / 'selfhost' / file).read_text()
                self.assert_matches_frontend(source[source.index('fn main('):])

    def test_nested_blocks_and_try(self):
        self.assert_matches_frontend(
            'fn f(){ with IO = stream { with Net = open() { try write() } '
            'try result; } with Clock = clock() {} }')

    def test_context_diagnostic_spans(self):
        for body in ('with = 0 {}', 'with error = value {}', 'with IO stream {}',
                     'with IO = stream() return', 'with IO = get() { try }'):
            with self.subTest(body=body):
                source = 'fn f(){ ' + body + ' }'
                _, diagnostic = _python_tree(source)
                self.assertIsNotNone(diagnostic)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual((error[0], int(error[2]), int(error[3])),
                                 (diagnostic.code, diagnostic.token.start, diagnostic.token.end))
