"""Bounded control-flow bodies share expression depth and preserve Python AST order."""
import unittest

from crank_lang.frontend.frontend import lex
from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class ControlFlowTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def error(self, source):
        run = self.parse_worker(source, steps=500000)
        self.assertEqual(run.returncode, 0, run.stderr)
        tree, error = _flat_tree(source, run.stdout)
        self.assertIsNone(tree)
        self.assertIsNotNone(error)
        return error

    def test_control_flow_matches_frontend(self):
        for source in (
            "fn f(x:bool) { if x { return } while !x {} if x {} else {} }",
            "fn f(x:i32)->i32 { if x < 0 {return -1} else if x == 0 {return 0} else {return 1} }",
            "fn f(x:i32) { while ready(x) and x >= 0 { if x > 2 { let y = x + 1 return y } "
            "else { let z = f(x) return z } }; return }",
            "fn f(){ if true { while false { return } } // arm\r\n else { return\r\n }; return }",
        ):
            with self.subTest(source=source):
                self.assert_matches_frontend(source)

    def test_error_locations_match_frontend(self):
        for source in ("fn f(){ if { return } }", "fn f(){ while x return }",
                       "fn f(){ if a {} else return }", "fn f(){ if x {} else if {} }",
                       "fn f(){ while x { return 7 }", "fn f(){ if x { return 0b2 } }"):
            with self.subTest(source=source):
                _, diagnostic = _python_tree(source)
                token = diagnostic.token
                tokens, _ = lex(source)
                index = next(i for i, t in enumerate(tokens) if t.start == token.start)
                error = self.error(source)
                self.assertEqual(error[0], diagnostic.code)
                self.assertEqual(tuple(map(int, error[1:])),
                                 (index, token.start, token.end, token.line, token.col))

    def test_unsupported_syntax_inside_control_flow(self):
        for source, spelling in (("fn f(){ while true { break outer } }", "outer"),
                                 ("fn f(){ if x { mut y:Other = 1 } }", "Other"),
                                 ("fn f(){ if x {} else { y = 1 defer cleanup() } }", "defer"),
                                 ("fn f(){ if x.foo { continue outer } }", "outer"),
                                 ("fn f(){ while x[0] { break outer } }", "outer")):
            with self.subTest(source=source):
                error = self.error(source)
                self.assertEqual(error[0], "E900")
                start = source.index(spelling)
                self.assertEqual(tuple(map(int, error[2:4])), (start, start + len(spelling)))

    def test_nested_blocks_and_else_if_share_the_depth_limit(self):
        self.assert_matches_frontend("fn f(){" + "if true {" * 23 + "}" * 24, steps=500000)
        for source in ("fn f(){" + "while true {" * 24 + "}" * 25,
                       "fn f(){" + "if true {} else " * 24 + "{} }"):
            with self.subTest(source=source):
                error = self.error(source)
                self.assertEqual(error[0], "E003")
                start = source.rindex("true")
                self.assertEqual(tuple(map(int, error[2:4])), (start, start + 4))
