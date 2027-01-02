"""Closure literals retain source captures, parameters, result and body."""
import unittest

from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class ClosureTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_complete_closures_example(self):
        source = (parser.ROOT / 'examples' / 'closures.crk').read_text()
        # Allow the same wall time as the other two-million-step parser fixtures.
        self.assert_matches_frontend(source, steps=2000000, timeout=60)

    def test_capture_modes_and_inference(self):
        for body in (
            'apply(fn []() {}, fn () -> void {return})',
            'map(fn [ref a, mut b, copy c, move d,](x,y,) { b += a[x] return c + d(y) })',
            'let f = try closure_in(mut space, fn [copy n](x:i32) -> E!i32 { return x+n })',
            'let f = fn // next\n [copy // name\r\n a](p:Node,q:[]u8) -> []u8 {return q}',
            'apply(fn [copy x](a) { return run(fn [copy a](b) { return a+b+x }) })',
            'let fn = 3 return fn',
        ):
            with self.subTest(body=body):
                self.assert_matches_frontend('fn test_closure(){' + body + '}', steps=500000)

    def test_invalid_captures_and_mixed_parameters(self):
        for literal in ('fn [n](x) {}', 'fn [clone x]() {}', 'fn [ref]() {}', 'fn [move error]() {}',
                        'fn [mut a copy b]() {}', 'fn [copy a] {}', 'fn (x, y:i32) {}',
                        'fn (x:i32, y) {}', 'fn (x:) {}', 'fn (x) -> {}'):
            source = 'fn f(){ let callback = ' + literal + ' }'
            with self.subTest(literal=literal):
                _, diagnostic = _python_tree(source)
                self.assertIsNotNone(diagnostic)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                tree, error = _flat_tree(source, run.stdout)
                self.assertIsNone(tree)
                self.assertEqual((error[0], int(error[2]), int(error[3])),
                                 (diagnostic.code, diagnostic.token.start, diagnostic.token.end))

    def test_capture_and_parameter_limits_are_separate(self):
        for literal, word in (('fn [' + 'copy a,' * 256 + 'move last]() {}', 'move'),
                              ('fn [copy a](' + 'x,' * 256 + 'last) {}', 'last')):
            source = 'fn f(){ let callback = ' + literal + ' }'
            with self.subTest(word=word):
                run = self.parse_worker(source, steps=2000000, timeout=60)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual((error[0], int(error[2])), ('E004', source.index(word)))
