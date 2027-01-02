"""The parser's in-place token matching keeps the trees and diagnostics of accept(), take() and expect()."""
import unittest
from unittest.mock import patch

from crank_lang.frontend import frontend

from crank_lang.frontend.frontend import Fault, Parser, Ty


def fault(parse, source):
    """(code, message, line, column, spelling) of the Fault that parsing source raises."""
    parser = Parser(source)
    with unittest.TestCase().assertRaises(Fault) as raised:
        parse(parser)
    d = raised.exception.diagnostic
    return d.code, d.message, d.token.line, d.token.col, d.token.text


def diagnostics(source):
    parser = Parser(source)
    parser.program()
    return [(d.code, d.message, d.token.line, d.token.col) for d in parser.diagnostics]


def shape(node):
    """A node as nested tuples of kind, value and children."""
    return (node.kind, node.value, *(shape(child) for child in node.children))


class TokenHelperTests(unittest.TestCase):
    def test_ident_reports_the_token_it_refused_and_does_not_move(self):
        for source, message in (("7", "Expected an identifier"), ("", "Expected an identifier"),
                                ("error", "error is a reserved word"), ("fail", "fail is a reserved word")):
            with self.subTest(source=source):
                parser = Parser(source)
                with self.assertRaises(Fault) as raised:
                    parser.ident()
                d = raised.exception.diagnostic
                self.assertEqual((d.code, d.message), ("E002", message))
                self.assertIs(d.token, parser.tokens[0])
                self.assertEqual(parser.pos, 0)
        parser = Parser("name next")
        self.assertIs(parser.ident(), parser.tokens[0])
        self.assertEqual(parser.pos, 1)

    def test_expect_matches_fixed_and_other_spellings(self):
        parser = Parser("( align")
        self.assertIs(parser.expect("("), parser.tokens[0])
        self.assertIs(parser.expect("align"), parser.tokens[1])  # not a fixed spelling: matched by text
        self.assertEqual(parser.pos, 2)
        self.assertEqual(fault(lambda p: p.expect(")"), "]"), ("E002", "Expected ')', found ']'", 1, 1, "]"))
        self.assertEqual(fault(lambda p: p.expect("align"), "x"), ("E002", "Expected 'align', found 'x'", 1, 1, "x"))
        self.assertEqual(fault(lambda p: p.expect("}"), ""), ("E002", "Expected '}', found '<eof>'", 1, 1, "<eof>"))

    def test_a_string_spelling_a_fixed_word_is_not_that_word(self):
        # Only "id" and "op" tokens carry a symbol, so a literal never matches a spelling.
        parser = Parser('","')
        self.assertIsNone(parser.accept(","))
        self.assertEqual(fault(lambda p: p.expect(","), '","'), ("E002", "Expected ',', found '\",\"'", 1, 1, '","'))


class TypeTests(unittest.TestCase):
    def test_a_bare_name_is_the_parser_s_one_named_type(self):
        parser = Parser("Point Point u8 = x")
        first, second, third = parser.typ(), parser.typ(), parser.typ()
        self.assertEqual((first, third), (Ty("Point"), Ty("u8")))
        self.assertIs(first, second)
        self.assertEqual(parser.t.text, "=")

    def test_applied_and_qualified_forms_are_still_read(self):
        for source, expected in (("ref u8", "ref u8"), ("[]u8", "[]u8"), ("[4]i32", "[4]i32"),
                                 ("Buffer(u8)", "Buffer(u8)"), ("Pair(i32, u8)", "Pair(i32, u8)"),
                                 ("shapes.Point", "shapes.Point"), ("Load!u32", "Load!u32"),
                                 ("fn(i32, u8) -> bool", "fn(i32, u8) -> bool")):
            with self.subTest(source=source):
                parser = Parser(source + " = x")
                self.assertEqual(str(parser.typ()), expected)
                self.assertEqual(parser.t.text, "=")
        self.assertEqual(Parser("task.Error").typ(), Ty("task.Error"))
        self.assertEqual(Parser("int.Carry(u64)").typ(), Ty("int.Carry(u64)"))
        self.assertEqual(Parser("own fn(i32) -> i32").typ().size, "own")
        self.assertEqual(Parser("shapes.Point").typ(qualified=False), Ty("shapes"))

    def test_type_diagnostics_keep_their_place(self):
        self.assertEqual(fault(lambda p: p.typ(), "!u8")[:4],
                         ("E316", "!T does not exist: a fallible function names its error enum", 1, 1))
        for name in ("Buffer", "Slab", "Id"):
            with self.subTest(name=name):
                self.assertEqual(fault(lambda p: p.typ(), f"{name} = x"), ("E002", "Expected '(', found '='", 1, len(name) + 2, "="))
        self.assertEqual(fault(lambda p: p.typ(), "7"), ("E002", "Expected an identifier", 1, 1, "7"))
        self.assertEqual(fault(lambda p: p.typ(), "fn x"), ("E002", "Expected '(', found 'x'", 1, 4, "x"))
        self.assertEqual(fault(lambda p: p.typ(), "task.Other")[0], "E309")
        self.assertEqual(fault(lambda p: p.typ(), "time.Other")[0], "E309")


class ExpressionTests(unittest.TestCase):
    def test_words_that_start_other_forms_still_name_variables(self):
        self.assertEqual(shape(Parser("ref + 1").expr()), ("binary", "+", ("name", "ref"), ("literal", 1)))
        self.assertEqual(shape(Parser("fn + own").expr()), ("binary", "+", ("name", "fn"), ("name", "own")))
        self.assertEqual(shape(Parser("ref x").expr()), ("prefix", "ref", ("name", "x")))
        self.assertEqual(shape(Parser("ref and x").expr()), ("binary", "and", ("name", "ref"), ("name", "x")))
        self.assertEqual(shape(Parser("try move x").expr()), ("prefix", "try", ("prefix", "move", ("name", "x"))))
        self.assertEqual(shape(Parser("true or false").expr()), ("binary", "or", ("literal", True), ("literal", False)))
        self.assertEqual(fault(lambda p: p.expr(), "own fn(i32)")[0], "E130")

    def test_calls_keep_their_arguments_and_diagnostics(self):
        self.assertEqual(shape(Parser("f()").expr()), ("call", None, ("name", "f")))
        self.assertEqual(shape(Parser("f(a, b,)").expr()), ("call", None, ("name", "f"), ("name", "a"), ("name", "b")))
        self.assertEqual(shape(Parser("f(a)(b).c[0]").expr()),
                         ("index", None, ("member", "c", ("call", None, ("call", None, ("name", "f"), ("name", "a")), ("name", "b"))),
                          ("literal", 0)))
        call = Parser("f(a, b)").expr()
        self.assertEqual((call.token.text, call.token.col), ("(", 2))
        self.assertEqual(fault(lambda p: p.expr(), "f(a b)"), ("E002", "Expected ')', found 'b'", 1, 5, "b"))
        self.assertEqual(fault(lambda p: p.expr(), "f(a,"), ("E002", "Expected an expression, found '<eof>'", 1, 5, "<eof>"))
        self.assertEqual(fault(lambda p: p.expr(), "f(a"), ("E002", "Expected ')', found '<eof>'", 1, 4, "<eof>"))

    def test_delimited_names_match_recursive_argument_parsing(self):
        class Recursive(Parser):
            def expr(self, *args, **kwargs):
                self.starts.append(self.pos)
                return super().expr(*args, **kwargs)

        for source in ("f(a, a, T, task, task_scope, spawn, error, fail,)",
                       "f(a, true, false, ref b, move c, try g(x), mut v)",
                       "f(0, 123, 001, 0x11, 0b01, 1.0, 1e2, 'x', true, false,)",
                       "f(0x_, 0b_)", "f(42 + 1, 0 as u8, false or true, true, 1,)",
                       "f(a, x.y, x.y(z), x[i], a as T, Point { x: a }, a + b)",
                       "f(a, x..y)", "f(a,", "f(try, a)", "f(a b)", "f(a, bad.)"):
            with self.subTest(source=source):
                def outcome(cls):
                    parser = cls(source, _lossless=False)
                    parser.starts = []
                    try: result = parser.expr()
                    except Fault as error: result = error.diagnostic
                    return result, parser.pos, parser.diagnostics

                self.assertEqual(outcome(Parser), outcome(Recursive))
        parser = Recursive("f(a, a)")
        parser.starts = []
        parser.expr()
        self.assertEqual(parser.starts, [0, 2, 4])
        parsed = Parser("f(a, a)").expr()
        self.assertIsNot(parsed.children[1], parsed.children[2])
        self.assertEqual([arg.token.start for arg in parsed.children[1:]], [2, 5])

    def test_no_discarded_names_for_record_and_task_expressions(self):
        for source, kind, value in (("Point { x: 1 }", "record", "Point"),
                                    ("spawn tasks, work()", "spawn", "spawn"),
                                    ("task_scope tasks = init() {}", "task_scope", "task_scope")):
            parser = Parser(source)
            with patch.object(frontend, "Node", wraps=frontend.Node) as node:
                self.assertEqual(parser.expr().kind, kind)
            self.assertFalse(any(c.args[0] == "name" and c.args[2] == value for c in node.call_args_list))

    def test_member_intrinsics_only_collapse_on_calls(self):
        for name in ("int.wrapping_add", "buffer.push", "byte_builder.len"):
            self.assertEqual(Parser(name).expr().kind, "member")
            self.assertEqual(shape(Parser(name + "(x)").expr()), ("call", None, ("name", name), ("name", "x")))
            self.assertEqual(Parser("obj." + name + "(x)").expr().children[0].kind, "member")

    def test_the_end_of_the_file_is_never_passed(self):
        for source in ("", "a +", "a.", "a[", "-"):
            with self.subTest(source=source):
                parser = Parser(source)
                with self.assertRaises(Fault) as raised:
                    parser.expr()
                self.assertEqual(raised.exception.diagnostic.code, "E002")
                self.assertEqual(raised.exception.diagnostic.token.kind, "eof")
                self.assertEqual(parser.pos, len(parser.tokens) - 1)

    def test_precedence_and_what_ends_an_expression(self):
        self.assertEqual(shape(Parser("a + b * c == d").expr()),
                         ("binary", "==", ("binary", "+", ("name", "a"), ("binary", "*", ("name", "b"), ("name", "c"))), ("name", "d")))
        self.assertEqual(shape(Parser("-a.b as u8 + 1").expr()),
                         ("binary", "+", ("cast", None, ("prefix", "-", ("member", "b", ("name", "a")))), ("literal", 1)))
        for source, rest in (("a = b", "="), ("a, b", ","), ("a { }", "{"), ("a\nb", "b"), ("a += 1", "+="), ("a .. b", "..")):
            with self.subTest(source=source):
                parser = Parser(source)
                self.assertEqual(shape(parser.expr()), ("name", "a"))
                self.assertEqual(parser.t.text, rest)
        self.assertEqual(Parser("Point { x: 1 }").expr().kind, "record")
        self.assertEqual(Parser("Point { x: 1 }").expr(record=False).kind, "name")

    def test_string_literals_reject_surrogates_only(self):
        self.assertEqual(Parser('"plain"').expr().value, "plain")
        self.assertEqual(Parser('"caf\u00e9 \u2603 \U0001f600"').expr().value, "caf\u00e9 \u2603 \U0001f600")
        self.assertEqual(Parser('"\\u00e9"').expr().value, "\u00e9")
        for source in ('"\\ud800"', '"a\\udfffb"', '"\u00e9\\ud83d"'):
            with self.subTest(source=source):
                self.assertEqual(fault(lambda p: p.expr(), source)[:4],
                                 ("E001", "Strings must contain valid Unicode scalar values", 1, 1))


class StatementTests(unittest.TestCase):
    def test_statements_take_one_semicolon_and_keep_assignments(self):
        parser = Parser("{ a = 1; b += 2\n c(); let d: i32 = 3; mut e = d }")
        body = parser.block()
        self.assertEqual([(n.kind, n.value) for n in body],
                         [("assign", "="), ("assign", "+="), ("expr", None), ("bind", "d"), ("bind", "e")])
        self.assertEqual(body[1].token.text, "+=")
        self.assertEqual(body[2].token.text, "c")
        self.assertEqual(body[3].attrs, {"mutable": False, "type": Ty("i32")})
        self.assertEqual(parser.t.kind, "eof")
        self.assertEqual(parser.diagnostics, [])

    def test_a_second_semicolon_is_still_a_diagnostic(self):
        self.assertEqual(diagnostics("fn main() { a();; b() }"), [("E002", "Expected an expression, found ';'", 1, 17)])

    def test_a_block_recovers_statement_by_statement(self):
        source = "fn main() {\n    let = 1\n    good()\n    f(a b)\n    let x: Buffer = 2\n}\n"
        parser = Parser(source)
        program = parser.program()
        self.assertEqual([(d.code, d.message, d.token.line, d.token.col) for d in parser.diagnostics],
                         [("E002", "Expected an identifier", 2, 9), ("E002", "Expected ')', found 'b'", 4, 9),
                          ("E002", "Expected '(', found '='", 5, 19)])
        self.assertEqual([n.kind for n in program.children[0].children], ["error", "expr", "error", "error"])

    def test_partial_call_does_not_consume_the_block_or_next_declaration(self):
        for call in ("print(", "print(1,", "print(nested(3,"):
            with self.subTest(call=call):
                parser = Parser("fn first() { " + call + " }\nfn later() { let = 3 }")
                tree = parser.program()
                self.assertEqual([n.value for n in tree.children], ["first", "later"])
                self.assertEqual([(d.code, d.token.line, d.token.text) for d in parser.diagnostics],
                                 [("E002", 1, "}"), ("E002", 2, "=")])

    def test_record_recovery_keeps_the_following_statement_and_function(self):
        for record in ("R { first: 1 second: 2 }", "R { first: 1 second: 2\n    }",
                       "R { first: S { x: 1 y: 2 } }", "R { first: }", "R { first: f(1, }"):
            with self.subTest(record=record):
                parser = Parser("fn first() {\n    let item = " + record + "\n    good()\n}\nfn later() {}")
                tree = parser.program()
                self.assertEqual([n.value for n in tree.children], ["first", "later"])
                self.assertEqual([n.kind for n in tree.children[0].children], ["error", "expr"])
                issue, = parser.diagnostics
                self.assertEqual((issue.code, issue.token.line), ("E002", 2))

    def test_recovery_skips_remaining_fields_across_lines(self):
        for fields in ("first: ,\n second: 2,", "first: R { x: ,\n y: 1 },\n second: 2,"):
            with self.subTest(fields=fields):
                parser = Parser("fn first() {\n let item = R {\n " + fields + "\n }\n good()\n}\nfn later() {}")
                tree = parser.program()
                self.assertEqual([n.value for n in tree.children], ["first", "later"])
                self.assertEqual([n.kind for n in tree.children[0].children], ["error", "expr"])
                issue, = parser.diagnostics
                self.assertEqual((issue.code, issue.token.line, issue.token.text), ("E002", 3, ","))

    def test_unbalanced_record_keeps_the_next_declaration(self):
        for ending in ("first: ,\n second: 2,\n}\n", "first: ,\n second: 2,\n", "first: 1,\n"):
            with self.subTest(ending=ending):
                parser = Parser("fn first() {\n let item = R {\n " + ending + "fn later() {}")
                tree = parser.program()
                self.assertEqual(tree.children[-1].value, "later")
                self.assertTrue(parser.diagnostics)
                self.assertEqual({d.code for d in parser.diagnostics}, {"E002"})

    def test_an_unclosed_block_reports_the_end_of_the_file(self):
        self.assertEqual(diagnostics("fn main() { a()"), [("E002", "Expected '}', found '<eof>'", 1, 16)])
        self.assertEqual(fault(lambda p: p.block(), "x"), ("E002", "Expected '{', found 'x'", 1, 1, "x"))


class SubclassTests(unittest.TestCase):
    def test_overridden_statement_block_and_record_hooks_see_every_form(self):
        seen = []

        class Recording(Parser):
            def stmt(self):
                first = self.pos
                node = super().stmt()
                seen.append(("stmt", node.kind, first, self.pos))
                return node

            def block(self):
                first = self.pos
                body = super().block()
                seen.append(("block", len(body), first, self.pos))
                return body

            def record_literal(self, *args, **options):
                node = super().record_literal(*args, **options)
                seen.append(("record", node.value))
                return node

        parser = Recording("fn main() { let p = Point { x: f(1), y: 2 }; if p.x > 0 { g(p) } else if p.y > 0 { h() } }")
        parser.program()
        self.assertEqual(parser.diagnostics, [])
        self.assertEqual(seen, [("record", "Point"), ("stmt", "bind", 5, 22), ("stmt", "expr", 29, 33), ("block", 1, 28, 34),
                                ("stmt", "expr", 42, 45), ("block", 1, 41, 46), ("stmt", "if", 35, 46), ("stmt", "if", 22, 46),
                                ("block", 2, 4, 47)])


if __name__ == "__main__":
    unittest.main()
