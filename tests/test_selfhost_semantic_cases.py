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
                         {"match": 16, "E101": 8, "E103": 10, "E104": 3, "E105": 3,
                          "E382": 2, "unsupported": 5})

    def test_diagnostic_codes_match_and_unsupported_controls_are_valid(self):
        root = Path(__file__).resolve().parents[1]
        for path, expected in CASES.items():
            with self.subTest(path=path):
                source = (root / path).read_text(encoding="utf-8")
                diagnostics = compile_source(source)[3]
                codes = [expected] if expected.startswith("E") else []
                self.assertEqual([diag.code for diag in diagnostics], codes)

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
