"""Concrete implementation syntax before trait method expansion."""
import unittest

from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class ImplementationTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_core_marker_and_method_implementations(self):
        for name in ('number', 'sort'):
            with self.subTest(name=name):
                source = (parser.ROOT / 'core' / (name + '.crk')).read_text()
                self.assert_matches_frontend('\n'.join(line for line in source.splitlines()
                                                       if line.startswith('impl ')), steps=1000000)

    def test_qualified_paths_and_local_projection(self):
        self.assert_matches_frontend(
            'impl lib // path\n .Read for host.Stream { '
            'fn read(self: ref host.Stream) -> i32 { return self.value } '
            'fn check(self: ref host.Stream) { let item: Source.Item = Read.read(self) } } '
            'impl lib.Read for host.FileAccess {} impl Equal for Item {}', steps=500000)

    def test_diagnostics(self):
        for source in ('impl Bad for Self {}', 'impl X for A { pub fn f(){} }',
                       'impl X for A { fn read() {} fn read() {} }',
                       'impl X for A {} impl X for A {}',
                       'impl a.X for b.Y {} impl a . X for b // comment\n .Y {}',
                       'type A {} impl Equal for A {} impl Equal for A from fields',
                       'type A {} impl Equal for A from fields impl Equal for A {}',
                       'impl X for A { fn f() {}', 'impl X for A { fn f() {}; }'):
            with self.subTest(source=source):
                _, diagnostic = _python_tree(source)
                self.assertIsNotNone(diagnostic)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                token = diagnostic.token
                self.assertEqual((error[0], *map(int, error[2:])),
                                 (diagnostic.code, token.start, token.end, token.line, token.col))
