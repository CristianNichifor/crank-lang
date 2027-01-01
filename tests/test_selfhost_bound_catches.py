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

    def test_complete_void_task_error_fallbacks(self):
        source = (parser.ROOT / 'tests/pass/task-error-void.crk').read_text()
        self.assert_matches_frontend(source, steps=1000000)

    def test_bound_expression_source_operands_and_precedence(self):
        for body in (
            'let x = read() catch |e| recover(e) return x',
            'return (ref x) + (read() catch |e| 1)',
            'return read() catch |why| error_message(why).len as i32 + 3',
            'print(read() catch |why| code(why))',
            'total += read() catch |e| code(e)',
            'read() catch |e| print(error_message(e))',
            'if read() catch |e| allowed(e) or ready { return 1 }',
            'return read() catch |e| recover(e) catch |why| handle(why)',
            'return read() catch |e| { return backup() catch |inner| code(inner) }',
        ):
            with self.subTest(body=body):
                self.assert_matches_frontend('fn f(){ ' + body + ' }')

    def test_unused_binding_preserves_name_and_exact_token(self):
        source = 'fn f(){return read() catch | // name\n unused | 0}'
        self.assert_matches_frontend(source)
        tree, _ = _python_tree(source)
        caught = tree[4][0][4][0][4][0]
        self.assertEqual(caught[0], 'catch_fallback')
        self.assertEqual(caught[2][0], 'unused')
        self.assertEqual(caught[2][1][2], source.index('unused'))
        self.assertEqual([operand[0] for operand in caught[4]], ['call', 'literal'])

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
