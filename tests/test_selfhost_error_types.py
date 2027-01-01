"""Source-backed error unions outside a function result."""
import unittest

from crank_lang.frontend.frontend import lex
from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class ErrorTypeTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_channel_result_handlers(self):
        source = (parser.ROOT / 'core/sync.crk').read_text()
        for name in ('expect_busy', 'block_refused'):
            start = source.index('fn ' + name + '(')
            with self.subTest(name=name):
                self.assert_matches_frontend(source[start:source.index('\n}', start) + 2])

    def test_nested_annotations(self):
        for source in (
            'fn f(x: Error!u8, y: ref io.Error!void, z: mut E!ref Item) -> Outer!T {}',
            'type Pair { left: Other!u8, right: ref io.Error!Buffer(T) }',
            'fn f(x: Buffer(ref u8), y: mut []ref i32, nested: Pair(E!u8, []F!T)) {}',
            'type Borrowed = ref Item enum Slot { Empty, Value(io.Error!ref Item) }',
            'fn f(x:T){ let result: io.Error!T = x as io.Error!T; let saved: ref T = x }',
            'fn f(x: E!F!void, y: [3]io.Error!fn(T) -> G!u8, z: fn(E!T) -> F!T) {}',
        ):
            with self.subTest(source=source):
                self.assert_matches_frontend(source)

    def test_first_fault(self):
        for source in ('fn f(x:E!) {}', 'fn f(x: !u8) {}', 'fn f(x:E! !void) {}',
                       'type T { x:E! }', 'fn f(x: F(T)!void) {}', 'fn f(x: Buffer(io.Error!)) {}'):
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

    def test_prefix_depth_is_shared(self):
        header = 'fn f(x: Buffer(' + 'E!ref ' * 11
        self.assert_matches_frontend(header + 'T)) {}')
        source = header + 'E!T)) {}'
        run = self.parse_worker(source)
        self.assertEqual(run.returncode, 0, run.stderr)
        _, error = _flat_tree(source, run.stdout)
        self.assertEqual((error[0], int(error[2])), ('E003', source.index('T)')))
