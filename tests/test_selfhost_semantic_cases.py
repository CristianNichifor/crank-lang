"""Guard the hosted semantic corpus against omitted or misclassified inputs."""

from collections import Counter
from pathlib import Path
import re
import unittest

from crank_lang.frontend.frontend import compile_source
from tools.checks.selfhost_semantic_cases import CASES
from tools.checks.selfhost_semantics import reference


class SemanticCaseTests(unittest.TestCase):
    def test_all_semantic_fixtures_are_pinned(self):
        root = Path(__file__).resolve().parents[1]
        files = (root / "tests/fixtures").glob("selfhost-semantic-*.crk")
        self.assertCountEqual(CASES.keys(), [path.relative_to(root).as_posix() for path in files])
        self.assertEqual(Counter(CASES.values()),
                         {"match": 33, "E101": 12, "E103": 21, "E104": 4, "E105": 4,
                          "E108": 3, "E110": 2, "E130": 2, "E140": 2, "E382": 3, "unsupported": 14})

    def test_diagnostic_codes_match_and_unsupported_controls_are_valid(self):
        root = Path(__file__).resolve().parents[1]
        for path, expected in CASES.items():
            with self.subTest(path=path):
                source = (root / path).read_text(encoding="utf-8")
                diagnostics = compile_source(source)[3]
                codes = [expected] if expected.startswith("E") else []
                self.assertEqual([diag.code for diag in diagnostics], codes)

    def test_context_controls_report_the_first_erroneous_operand(self):
        for name, token in (
            ("contextual-initializer", b"2147483648"),
            ("contextual-left", b"2147483648"),
            ("contextual-comparison", b"2147483648"),
            ("untyped-first", b"/"),
            ("context-parameter", b"context"),
            ("context-binding", b"context"),
            ("io-parameter", b"IO"),
            ("io-binding", b"IO"),
        ):
            with self.subTest(name=name):
                data = Path(__file__).with_name("fixtures").joinpath(f"selfhost-semantic-{name}.crk").read_bytes()
                start = data.rindex(token)
                self.assertEqual(reference(data.decode())["span"], [start, start + len(token)])

    def test_matched_fixtures_exercise_every_scalar_operator(self):
        root = Path(__file__).resolve().parents[1]
        operators = {}
        for path, expected in CASES.items():
            if expected != "match":
                continue
            data = (root / path).read_bytes()
            facts = reference(data.decode("utf-8"))["expressions"]
            symbols = []
            for fact in facts:
                if "operator" in fact:
                    start, end = fact["operator"]
                    symbol = data[start:end].decode("ascii")
                    symbols.append(symbol)
                    self.assertEqual(fact["type"], "i32" if symbol in {"+", "-", "*", "/", "%"} else "bool")
            operators[path] = symbols
        self.assertEqual({symbol for row in operators.values() for symbol in row},
                         {"+", "-", "*", "/", "%", "==", "!=", "<", ">", "<=", ">=", "and", "or"})
        self.assertEqual(operators["tests/fixtures/selfhost-semantic-precedence.crk"],
                         ["*", "+", "+", "/", "-", "%"])

    def test_shadowed_name_uses_restore_the_outer_type_and_declaration(self):
        data = Path(__file__).with_name("fixtures").joinpath("selfhost-semantic-nested.crk").read_bytes()
        uses = reference(data.decode("utf-8"))["uses"]
        outer, inner, initializer, condition, after = [list(m.span()) for m in re.finditer(rb"value", data)]
        self.assertEqual([use for use in uses if data[slice(*use["use"])] == b"value"], [
            {"use": initializer, "declaration": outer, "type": "i32"},
            {"use": condition, "declaration": inner, "type": "bool"},
            {"use": after, "declaration": outer, "type": "i32"},
        ])

    def test_else_if_covers_both_conditions_and_all_return_sites(self):
        data = Path(__file__).with_name("fixtures").joinpath("selfhost-semantic-else-if.crk").read_bytes()
        flow = reference(data.decode("utf-8"))["flow"]
        self.assertEqual([(site["kind"], data[slice(*site["expression"])], site["type"]) for site in flow],
                         [("if", b"<", "bool"), ("return", b"-", "i32"), ("if", b"==", "bool"),
                          ("return", b"0", "i32"), ("return", b"1", "i32")])

    def test_call_arguments_match_the_declared_order_and_types(self):
        data = Path(__file__).with_name("fixtures").joinpath("selfhost-semantic-call-arguments.crk").read_bytes()
        facts = reference(data.decode("utf-8"))
        signature = facts["signatures"][0]
        call, = facts["calls"]
        self.assertEqual(call["declaration"], signature["declaration"])
        self.assertEqual(call["type"], "i32")
        self.assertEqual([(data[slice(*item["span"])], item["type"]) for item in signature["parameters"]],
                         [(b"left", "i32"), (b"gate", "bool"), (b"right", "i32")])
        self.assertEqual([(data[slice(*item["span"])], item["type"]) for item in call["arguments"]],
                         [(b"+", "i32"), (b"<", "bool"), (b"limit", "i32")])

    def test_nested_calls_link_the_outer_argument_to_the_inner_call(self):
        data = Path(__file__).with_name("fixtures").joinpath("selfhost-semantic-call-nested.crk").read_bytes()
        inner, outer = reference(data.decode("utf-8"))["calls"]
        self.assertEqual(inner["declaration"], outer["declaration"])
        self.assertGreater(inner["callee"][0], outer["callee"][0])
        self.assertEqual(outer["arguments"], [{"span": inner["call"], "type": "i32"}])

    def test_assignment_operators_are_distinct_and_in_source_order(self):
        data = Path(__file__).with_name("fixtures").joinpath("selfhost-semantic-assign-compound.crk").read_bytes()
        assignments = reference(data.decode("utf-8"))["assignments"]
        self.assertEqual([data[slice(*site["operator"])] for site in assignments],
                         [b"=", b"+=", b"-=", b"*=", b"/=", b"%="])

    def test_assignments_restore_the_outer_mutable_after_a_shadow(self):
        data = Path(__file__).with_name("fixtures").joinpath("selfhost-semantic-assign-shadow.crk").read_bytes()
        facts = reference(data.decode("utf-8"))
        outer, inner, first, second, _ = [list(m.span()) for m in re.finditer(rb"value", data)]
        self.assertEqual([(m["declaration"], m["type"]) for m in facts["mutables"]],
                         [(outer, "i32"), (inner, "bool")])
        self.assertEqual([(a["target"], a["declaration"], a["type"]) for a in facts["assignments"]],
                         [(first, inner, "bool"), (second, outer, "i32")])

    def test_while_condition_and_nested_sites_remain_in_source_order(self):
        data = Path(__file__).with_name("fixtures").joinpath("selfhost-semantic-while-nested.crk").read_bytes()
        flow = reference(data.decode("utf-8"))["flow"]
        self.assertEqual([(site["kind"], data[slice(*site["expression"])], site["type"]) for site in flow],
                         [("while", b"<", "bool"), ("if", b">", "bool"), ("return", b"total", "i32")])
