"""Scalar record declarations in the bounded Crank parser."""
import unittest

from crank_lang.frontend.frontend import lex
from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class RecordTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_records_match_frontend(self):
        for source in (
            "pub type Empty {} type Marker {}",
            "module point\nimport a.{b}\ntype Point { x:i32 y:i32, } fn f() {}",
            "/// doc\r\npub // visible\r\n type Flags { private x: mut i8; y: mut i16,; private z:u16 }",
            "type Names { align: str; private: bool; private private: usize }",
            "fn f() {} type Data { a:u8, b:u32 c:u64 d:i64 e:f32 f:f64; }",
        ):
            with self.subTest(source=source):
                self.assert_matches_frontend(source)

    def test_first_error_matches_frontend(self):
        for source in ("type {", "pub type Name", "type R { field i8 }",
                       "type R { field: }", "type R { item:u16,, }",
                       "type R { private error: bool }", "type R { item: fail }",
                       "type fail {}", "type R {\r\n x:i8 // no brace\r\n",
                       "type R { : bool } @"):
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

    def test_unsupported_record_forms(self):
        for source, spelling in (("type Id = u32", "="),
                                 ("type R { a: [N*M]u8 }", "*"),
                                 ("type R { align(16) tag:u8 }", "align"), ("type R { x:ref dyn Value }", "dyn")):
            with self.subTest(source=source):
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual(error[0], "E900")
                start = source.index(spelling)
                self.assertEqual(tuple(map(int, error[2:4])), (start, start + len(spelling)))

    def test_generic_implementation_with_a_borrowed_field(self):
        self.assert_matches_frontend(
            'pub(package) const START: usize = 0\n'
            'pub(package) type Pair(comptime T: Type) { private source: ref T }\n'
            'trait Read { type Item fn get(self: ref Self) -> ref Item }\n'
            'impl(comptime T: Type) Read for Pair(T) { '
            'fn get(self: ref Pair(T)) -> ref T { return ref self.source } }', steps=500000)

    def test_reference_fields_are_distinct_from_parameter_modes(self):
        for source in (
            'pub type Pairs(comptime V: Type) { private source: ref Map(V) } '
            'pub type Pair(comptime V: Type) { key: []u8, value: ref V }',
            'type Entry { id: ref i32, data: ref []u8, private slot: mut ref store.Cell(T) } '
            'fn read(input: ref Entry) { let x = input.id }',
            'type Row { callback: ref fn(i32) -> i32, bytes: ref [N + 1]u8 }',
        ):
            with self.subTest(source=source):
                self.assert_matches_frontend(source)

    def test_named_fields_and_parser_state(self):
        declarations = (parser.ROOT / 'selfhost/parser.crk').read_text().split('fn trivia(')[0]
        self.assertIn('owned_list.List(Node)', declarations)
        self.assert_matches_frontend(declarations, steps=2000000)
        self.assert_matches_frontend(
            'type Row { private cell: mut page . Cell( // nested\r\n'
            '  list.List(Node), Pair(usize, bits.Flag)) next: Row, item: bits.Entry }')

    def test_malformed_named_fields(self):
        for spelling in ('a.', 'a.42', 'a.List()', 'a.List(X,)', 'a.List(X', 'a.Map(A B)',
                         'List(\r\n // item\r\n fail)', 'Map(K, list.List(V)'):
            with self.subTest(spelling=spelling):
                source = 'type R { f: ' + spelling + ' }'
                _, diagnostic = _python_tree(source)
                token = diagnostic.token
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual(error[0], diagnostic.code)
                self.assertEqual(tuple(map(int, error[2:])),
                                 (token.start, token.end, token.line, token.col))

    def test_type_depth_and_arity_limits(self):
        for prefix, valid, excess, suffix, code in (
                ('type R { item: ' + 'ref ' * 23, 'X', 'ref X', ' }', 'E003'),
                ('type R { item: ' + 'T(' * 23, 'X', 'T(X)', ')' * 23 + ' }', 'E003'),
                ('type R { item: T(' + 'A,' * 255, 'A', 'A,X', ') }', 'E004')):
            with self.subTest(code=code):
                self.assert_matches_frontend(prefix + valid + suffix, steps=2000000)
                source = prefix + excess + suffix
                run = self.parse_worker(source, steps=2000000)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual(error[0], code)
                at = source.index('X')
                self.assertEqual(tuple(map(int, error[2:])), (at, at + 1, 1, at + 1))
