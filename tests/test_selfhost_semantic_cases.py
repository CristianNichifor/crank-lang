"""Guard the hosted semantic corpus against omitted or misclassified inputs."""

from collections import Counter
from pathlib import Path
import unittest

from crank_lang.frontend.frontend import compile_source
from tools.checks.selfhost_semantic_cases import CASES


class SemanticCaseTests(unittest.TestCase):
    def test_all_semantic_fixtures_are_pinned(self):
        root = Path(__file__).resolve().parents[1]
        files = (root / "tests/fixtures").glob("selfhost-semantic-*.crk")
        self.assertCountEqual(CASES.keys(), [path.relative_to(root).as_posix() for path in files])
        self.assertEqual(Counter(CASES.values()), {"match": 4, "E101": 3, "unsupported": 2})

    def test_unknown_names_reach_semantic_checking_and_controls_are_valid(self):
        root = Path(__file__).resolve().parents[1]
        for path, expected in CASES.items():
            with self.subTest(path=path):
                source = (root / path).read_text(encoding="utf-8")
                diagnostics = compile_source(source)[3]
                codes = ["E101"] if expected == "E101" else []
                self.assertEqual([diag.code for diag in diagnostics], codes)
