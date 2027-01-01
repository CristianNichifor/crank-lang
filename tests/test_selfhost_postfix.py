"""Source-backed postfix expressions in the bounded Crank parser."""
import unittest

from crank_lang.frontend.frontend import lex
from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class PostfixTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def error(self, source):
        run = self.parse_worker(source, steps=500000)
        self.assertEqual(run.returncode, 0, run.stderr)
        tree, error = _flat_tree(source, run.stdout)
        self.assertIsNone(tree)
        self.assertIsNotNone(error)
        return error

    def test_postfix_precedence_and_source_positions(self):
        for source in (
            "fn f(){ return -rows[i + 1].count * scale(x.y[0]) + (a + b).z }",
            "fn f(){ if rows[i].active { return d[0..2].len } while e.count != 0 {return h()[i]} }",
            "fn f(){ let a = call().field[lookup(i)][j].tail[1..size()] return a[0] }",
            "fn f(){ return a // base\r\n . // field\r\n data[items[k].start..last + 1] }",
            "fn f(){ return data[i].items[at..].len + b[0..][k] }",
        ):
            with self.subTest(source=source):
                self.assert_matches_frontend(source)

    def test_bad_field_index_and_range_diagnostics_match_python(self):
        for expr in ("a.", "a.3", "a.fail", "a.error", "a[]", "a[1", "a[0b2]",
                     "a[1..2..3]", "a[..]", "f()[1..]", "a[0].b[x..]"):
            with self.subTest(expr=expr):
                source = "fn f(){ return " + expr + " }"
                _, diagnostic = _python_tree(source)
                self.assertIsNotNone(diagnostic)
                token = diagnostic.token
                tokens, _ = lex(source)
                index = next(i for i, t in enumerate(tokens) if t.start == token.start)
                error = self.error(source)
                self.assertEqual(error[0], diagnostic.code)
                self.assertEqual(tuple(map(int, error[1:])),
                                 (index, token.start, token.end, token.line, token.col))

    def test_calls_through_index_or_call_results_are_unsupported(self):
        for expr in ("get()(x)", "a[i](x)", "(try f())(x)"):
            with self.subTest(expr=expr):
                source = "fn f(){ return " + expr + " }"
                error = self.error(source)
                self.assertEqual(error[0], "E900")
                at = source.rindex("(")
                self.assertEqual(tuple(map(int, error[2:4])), (at, at + 1))

    def test_chains_are_iterative_but_nested_indexes_consume_depth(self):
        self.assert_matches_frontend("fn f(){ return a" + ".x[0]" * 30 + " }", steps=500000)
        self.assert_matches_frontend("fn f(){ return " + "a[" * 22 + "i" + "]" * 22 + " }", steps=500000)
        for prefix, excess in (("a[" * 23, "i"), ("a[" * 22 + "a[0..", "0"),
                               ("a[0.." + "a[" * 22, "i")):
            with self.subTest(prefix=prefix):
                source = "fn f(){ return " + prefix + "i" + "]" * 23 + " }"
                error = self.error(source)
                self.assertEqual(error[0], "E003")
                at = source.index(excess)
                self.assertEqual(tuple(map(int, error[2:4])), (at, at + 1))

    def test_driver_rejects_invalid_postfix_metadata(self):
        for kind, token, flag, count in ((25, 0, 0, 2), (25, 1, 0, 1), (26, 1, 1, 2),
                                         (26, 1, 0, 1), (27, 1, 0, 2), (27, 1, 2, 1)):
            with self.subTest(kind=kind, token=token, flag=flag, count=count):
                output = (f"OK 0 3 2\nN {kind} {token} {token} {flag} 0 0 {count}\n"
                          "N 8 0 0 0 0 0 0\nN 8 2 2 0 0 0 0\nE 1\nE 2\n")
                with self.assertRaisesRegex(AssertionError, "Invalid postfix node"):
                    _flat_tree("xs[i]", output.encode("ascii"))
