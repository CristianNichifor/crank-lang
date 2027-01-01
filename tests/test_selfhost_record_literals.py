"""Record construction and block disambiguation in the bounded Crank parser."""
import unittest

from crank_lang.frontend.frontend import lex
from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class RecordLiteralTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_actual_parser_append_node(self):
        source = (parser.ROOT / 'selfhost' / 'parser.crk').read_text()
        self.assert_matches_frontend(
            source[source.index('fn append_node('):source.index('fn append_edge(')], steps=500000)

    def test_constructor_names_field_order_and_shorthand(self):
        for body in (
            'return Empty {}',
            'let row = data.Row { x, y: Pair { left: move item, right: -1 }, } return row',
            'if Ready { consume(Node, Node { kind: 1 }) }',
            'return value(Row { tag: item[i] }).id + Point { x, y }.x',
            'return ns // qualifier\r\n . Item { inner: child.Item { x }, x, }',
        ):
            with self.subTest(body=body):
                self.assert_matches_frontend('fn f(){ ' + body + ' }')

    def test_headers_do_not_consume_blocks(self):
        for body in (
            'if Ready {} while !Done {} if n == m.End { return 1 }',
            'if check(Row { x }) { return Empty {} }',
            'if (Point { x }).valid {} while ready(rows[Item { x }.index]) {}',
            'for item in Items {} for i in Start..End {}',
            'match Code { 1 { return One {} } _ {} }',
            'with IO = io.Writer { fd } { flush() } with IO = open(file) {}',
        ):
            with self.subTest(body=body):
                self.assert_matches_frontend('fn f(){ ' + body + ' }', steps=500000)

    def test_first_constructor_error(self):
        for body in (
            'return Item { x, x }', 'return Item { x: 1, x: }',
            'return Item { move x }', 'return Item { x 1 }', 'return Item { a: 1 b: 2 }',
            'return Item { a: }', 'return Item { x,, }', 'return Item { fail }',
            'with IO = Stream {}', 'return ns.Item { x:',
        ):
            with self.subTest(body=body):
                source = 'fn f(){ ' + body + ' }'
                _, diagnostic = _python_tree(source)
                token = diagnostic.token
                tokens, _ = lex(source)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual(error[0], diagnostic.code)
                self.assertEqual(tuple(map(int, error[1:])),
                                 (tokens.index(token), token.start, token.end, token.line, token.col))

    def test_unsupported_constructors_do_not_lose_type_arguments_or_variant(self):
        for expr, token in (('Pair(T) { x }', '{'), ('State.Ready { x }', 'Ready')):
            with self.subTest(expr=expr):
                source = 'fn f(){ return ' + expr + ' }'
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual((error[0], int(error[2])), ('E900', source.index(token, 8)))
