"""Direct catch operands and projection of the frontend's synthetic bindings."""
import unittest

from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class BoundCatchTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_complete_config_location_and_port_validation(self):
        examples = parser.ROOT / 'examples'
        self.assert_matches_frontend((examples / 'config-location.crk').read_text(), steps=1000000)
        source = (examples / 'error-context.crk').read_text()
        prefix, boundary, _ = source.partition('fn main(')
        self.assertTrue(boundary)
        self.assert_matches_frontend(prefix, steps=1500000)

    def test_direct_operand_and_nested_handlers(self):
        for body in (
            'let x = read() catch { return }; return x',
            'mut x:i32 = read() catch |e| {log(e) return 1}',
            'x = read() catch |why| {fail why}',
            'return read() catch |e| {return backup() catch |inner| {log(e, inner) return 0}}',
            'read() catch | // name\r\n why | {print(error_name(why))}',
            'read() catch |unused| {}',
            'if ok { read() catch { return } }',
        ):
            with self.subTest(body=body):
                self.assert_matches_frontend('fn f(){ ' + body + ' }', steps=500000)

    def test_immediate_exits(self):
        for body in (
            'let x = read() catch return -1; return x',
            'return read() catch |e| fail e',
            'read() catch fail E.End',
            'while ok { read() catch break; step() catch continue }',
            'read() catch return // done\n    print(1)',
        ):
            with self.subTest(body=body):
                self.assert_matches_frontend('fn f(){ ' + body + ' }')

    def test_malformed_binding_matches_frontend(self):
        for suffix in ('| | {}', '|fail| {}', '|e {}', '|why| { return 1', '|e| fail;'):
            with self.subTest(suffix=suffix):
                source = 'fn f(){ read() catch ' + suffix + ' }'
                _, diagnostic = _python_tree(source)
                self.assertIsNotNone(diagnostic)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                tree, error = _flat_tree(source, run.stdout)
                self.assertIsNone(tree)
                self.assertEqual((error[0], int(error[2]), int(error[3])),
                                 (diagnostic.code, diagnostic.token.start, diagnostic.token.end))
