"""Prefix operands and qualified calls in the bounded Crank parser."""
import unittest

from crank_lang.frontend.frontend import (BUFFER_INTRINSICS, BYTE_BUILDER_INTRINSICS,
                                          NUMERIC_INTRINSICS, lex)
from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class CallTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_prefix_operands_and_member_call_precedence(self):
        for expr in (
            "try io.read_all(mut heap)",
            "try a.b(x, ref items[i].field, move data,) + c.d(try e.f()) * 2",
            "try try (get().stream.read)(mut data[0..n]).len",
            "ref or ref and ref(x)",
            "a[i].f(x) + thing.int.wrapping_add(y) + buffer.other(z)",
            "(int).wrapping_add(x, y) + (int.wrapping_add)(x, y)",
            "try io // namespace\r\n . read( ref // mode\r\n handle )",
        ):
            with self.subTest(expr=expr):
                self.assert_matches_frontend("fn f(){ return " + expr + " }")

    def test_intrinsics_fold_to_names_at_member_tokens(self):
        names = sorted(NUMERIC_INTRINSICS | BUFFER_INTRINSICS | BYTE_BUILDER_INTRINSICS)
        # Syntax only. No intrinsic arity or type checking takes place.
        source = "fn f(){ " + " ".join(f"let a{i} = {name}(x)" for i, name in enumerate(names)) + " }"
        self.assert_matches_frontend(source, steps=2000000)

    def test_malformed_operand_and_arguments_match_first_diagnostic(self):
        for expr in ("try", "try io.()", "try io.read(mut )", "m.call(move ,)", "try x.y(1,,2)", "try io.read(0xZZ)"):
            with self.subTest(expr=expr):
                source = "fn f(){ return " + expr + " }"
                _, diagnostic = _python_tree(source)
                token = diagnostic.token
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual(error[0], diagnostic.code)
                tokens, _ = lex(source)
                self.assertEqual(tuple(map(int, error[1:])), (tokens.index(token), token.start, token.end,
                                                             token.line, token.col))

    def test_try_and_call_operands_share_the_expression_depth_limit(self):
        prefix = "fn f(){ return " + "try " * 21
        self.assert_matches_frontend(prefix + "mod.read(x) }")
        source = prefix + "mod.read(try x) }"
        run = self.parse_worker(source)
        self.assertEqual(run.returncode, 0, run.stderr)
        _, error = _flat_tree(source, run.stdout)
        self.assertEqual(error[0], "E003")
        at = source.index("x")
        self.assertEqual(tuple(map(int, error[2:])), (at, at + 1, 1, at + 1))
