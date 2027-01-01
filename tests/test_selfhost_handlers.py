"""Destructuring and return handlers from the bounded parser's own implementation."""
import unittest

from crank_lang.frontend.frontend import lex
from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class HandlerTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_parser_handler_and_state_pattern(self):
        source = (parser.ROOT / 'selfhost/parser.crk').read_text()
        handler = source[source.index('fn decode_literal('):source.index('fn message_unique(')]
        pattern = source[source.index('let State {'):source.index('return ParseResult {')]
        self.assert_matches_frontend(handler + 'fn release(){' + pattern + '}', steps=2000000)

    def test_destructuring_and_return_catch_blocks(self):
        for body in (
            'let Point { x, y: second } = move p return read(x, second) catch { return 0 }',
            'let m.Pair(i32, u8) { left: a, right: b, } = get(); let Empty {} = e',
            'return io.read() catch { }',
            'if ok { return take() catch { return backup() catch { return 0 } } }',
            'while running { return x + f(a) catch { log(a) return 0 } }',
            'match x { 0 { return y catch { return 0 } } _ { return z catch { return 1 } } }',
        ):
            with self.subTest(body=body):
                self.assert_matches_frontend('fn f(){ ' + body + ' }')

    def test_malformed_destructuring_and_return_catch_spans(self):
        for body in ('mut T {x} = v', 'let T {x, x: y} = v', 'let T {x:_} = v',
                     'let T {a:} = v', 'let T {a b} = v', 'let T {a} v',
                     'let T {a} = ', 'return f() catch { return 0 '):
            with self.subTest(body=body):
                source = 'fn f(){ ' + body + ' }'
                _, diagnostic = _python_tree(source)
                self.assertIsNotNone(diagnostic)
                token = diagnostic.token
                tokens, _ = lex(source)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual(error[0], diagnostic.code)
                self.assertEqual(tuple(map(int, error[1:])), (tokens.index(token), token.start, token.end,
                                                              token.line, token.col))

    def test_variant_match_and_expression_fallback_share_exported_type(self):
        self.assert_matches_frontend(
            'pub enum Choice { Empty, Value(i32) }\n'
            'impl Equal for Choice from fields\n'
            'error Read { Missing }\n'
            'fn read(item: Choice) -> Read!i32 { match item { '
            'Choice.Empty { fail Read.Missing } Choice.Value(n) { return n } } }\n'
            'test "payload" { let item = Choice.Value(7) '
            'assert(item != Choice.Empty) assert_equal(read(item) catch -1, 7) }')

    def test_expression_fallback_precedence_and_placement(self):
        for body in ('let x = read() catch -1 return x', 'return read() catch 0',
                     'return a + b catch c or d catch 1', 'print(get() catch f(x) * 2)',
                     'return (read() catch 0) + 1', 'done() catch fallback()',
                     'if read() catch false { return 1 } return 0'):
            with self.subTest(body=body):
                self.assert_matches_frontend('fn f(){ ' + body + ' }')

    def test_missing_fallback_uses_frontend_error_span(self):
        source = 'fn f(){ let value = read() catch }'
        _, diagnostic = _python_tree(source)
        run = self.parse_worker(source)
        self.assertEqual(run.returncode, 0, run.stderr)
        _, error = _flat_tree(source, run.stdout)
        self.assertEqual((error[0], int(error[2]), int(error[3])),
                         (diagnostic.code, diagnostic.token.start, diagnostic.token.end))

    def test_nested_handlers_and_bound_expression_fallbacks_remain_unsupported(self):
        for body in ('let x = read() catch |e| recover(e)', 'return get(read() catch { return 0 })',
                     'for i in 0..limit() catch return {}',
                     'return (ref x) + (read() catch |e| 1)'):
            with self.subTest(body=body):
                source = 'fn f(){ ' + body + ' }'
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual(error[0], 'E900')
                self.assertEqual(int(error[2]), source.index('catch'))

    def test_handler_placement_and_earlier_syntax_errors(self):
        fixtures = ('catch-binding-in-while', 'catch-binding-not-first', 'catch-block-empty-not-first',
                    'catch-block-not-first', 'catch-leave-in-while', 'catch-leave-not-first', 'range-loop-catch-end')
        sources = [(parser.ROOT / 'tests/reject' / (name + '.crk')).read_text() for name in fixtures]
        sources.extend('fn f(){ ' + body + ' }' for body in (
            'items[i] = read() catch |why| {fail why}', 'defer read() catch {return}',
            'return yes and (read() catch { return })', 'while f() catch |bad {return} {}',
        ))
        for source in sources:
            with self.subTest(source=source):
                _, diagnostic = _python_tree(source)
                token = diagnostic.token
                tokens, _ = lex(source)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual(error[0], diagnostic.code)
                self.assertEqual(tuple(map(int, error[1:])), (tokens.index(token), token.start, token.end,
                                                              token.line, token.col))

    def test_ordinary_fallback_in_restricted_positions(self):
        self.assert_matches_frontend(
            'fn f(){ while read() catch false { return } for i in start..limit() catch 0 {} '
            'items[i] = read() catch 1 return g() + (read() catch 2) }')
