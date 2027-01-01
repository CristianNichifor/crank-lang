"""Fixed-size array syntax in the bounded Crank parser."""
import unittest

from crank_lang.frontend.frontend import lex
from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class ArrayTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_direct_aggregates(self):
        source = (parser.ROOT / 'examples' / 'direct-aggregates.crk').read_text()
        self.assert_matches_frontend(source[:source.index('enum Choice')] +
                                     source[source.index('fn recursive('):source.index('export extern "C" fn repeated(')])

    def test_fixed_arrays(self):
        for source in (
            'fn f(x: mut [0x2]Item, y: ref [N][]T) -> E![0]Item { return [0]Item {} }',
            'type Box { x: [1]Pair([]u8, [2]m.Item) } fn f(){ let a: [01]u8 = [0b1]u8 { repeat(), } }',
            'fn f(){ mut a: [1][2]u8 = [1][2]u8 { [2]u8 {1, 2} } return a[0][1] }',
            'fn f(){ return [1]Row { Row { values: [ // size\n 2]i32 { x + y, call() } } }[0].values }',
            'fn f(x: [2]T){ return x as [2]U }',
        ):
            with self.subTest(source=source):
                self.assert_matches_frontend(source)

    def test_repeat_initializers(self):
        for body in (
            'return [3]i32 { repeat -1, }',
            'return [96]u8 { repeat 0 }',
            'return [N]u8 { repeat x + a[1] }',
            'return [2][3]i32 { repeat [3]i32 { repeat seed } }',
            'return [0]i32 { repeat 1 }',
            'return [3]Pair { repeat Pair { left: v, right: n as i32 } }',
            'return [2]Cell { repeat Cell.Full(seed) }',
        ):
            with self.subTest(body=body):
                self.assert_matches_frontend('fn f(){ ' + body + ' }')

    def test_array_faults(self):
        for source in ('fn f(a: [2) {}', 'fn f(){ return [1]u8 { 1 2 } }',
                       'fn f(){ let a = [0]u8 }', 'fn f(a: [0b2]u8) {}',
                       'fn f(){ return [2]i32 { repeat } }', 'fn f(){ return [2]i32 { repeat, } }',
                       'fn f(){ return [2]i32 { repeat 0, 1 } }', 'fn f(){ return [2]i32 { repeat try read() } }',
                       'fn f(){ return [2]i32 { repeat x catch 0 } }',
                       'fn f(){ return [2]i32 { repeat read(move x) } }'):
            with self.subTest(source=source):
                _, diagnostic = _python_tree(source)
                token = diagnostic.token
                tokens, _ = lex(source)
                index = next(i for i, t in enumerate(tokens) if t.start == token.start)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual(error[0], diagnostic.code)
                self.assertEqual(tuple(map(int, error[1:])),
                                 (index, token.start, token.end, token.line, token.col))

    def test_subset_and_depth(self):
        for source, code, word in (
            ('fn f(a: [1.5]u8) {}', 'E900', '1.5'),
            ('fn f(a: ' + '[1][]' * 12 + 'u8) {}', 'E003', 'u8'),
        ):
            with self.subTest(source=source):
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual((error[0], int(error[2])), (code, source.index(word)))
