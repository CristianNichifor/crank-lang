"""Guard the hosted semantic corpus against omitted or misclassified inputs."""

from collections import Counter
from pathlib import Path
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
                         {"match": 10, "E101": 4, "E103": 7, "E382": 2, "unsupported": 3})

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
