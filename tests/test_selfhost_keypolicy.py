"""Key policy declarations in the bounded parser."""
import unittest

from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class KeyPolicyTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_collection_sources(self):
        for path in ('examples/owning-key-policies.crk', 'tests/pass/key-policy.crk',
                     'tests/pass/key-policy-qualified.crk'):
            with self.subTest(path=path):
                self.assert_matches_frontend((parser.ROOT / path).read_text(), steps=3000000)

    def test_visibility_generic_keys_and_member_order(self):
        self.assert_matches_frontend(
            'pub keypolicy Basic(i32) { hash: h equal: eq } '
            'pub(package) keypolicy K(m.Key(T)) { equal: m // note\n .e,; hash: h; } '
            'keypolicy Local(Buffer(u8)) { hash: a.b, equal: c.d, } impl Equal for Basic from fields')

    def test_diagnostics(self):
        for source in ('keypolicy K(T) {}', 'keypolicy K(T) { equal: e }',
                       'keypolicy K(T) { hash: h, hash: g }', 'keypolicy K(T) { other: f }',
                       'keypolicy K(T) { hash h }', 'keypolicy K(T) { hash: m. }',
                       'keypolicy K(T) { hash: h', 'keypolicy K(T) { equal: fail }'):
            with self.subTest(source=source):
                _, diagnostic = _python_tree(source)
                self.assertIsNotNone(diagnostic)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                token = diagnostic.token
                self.assertEqual((error[0], *map(int, error[2:])),
                                 (diagnostic.code, token.start, token.end, token.line, token.col))
