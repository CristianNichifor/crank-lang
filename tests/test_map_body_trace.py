"""Observational map profiling never answers a compiler request."""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Checker, Node, Token
from tools.bench.benchmark_private_edits import _profile_bodies
from tools.profiling import map_body_trace as trace


class MapBodyTraceTests(unittest.TestCase):
    def setUp(self):
        token = Token("name", "get", 0, 3, 1, 1, "/compiler/core/map.crk")
        self.fn = Node("fn", token, "get__ct_1", attrs={"specialization_identity": "get(Place)"})
        self.path = Path("/compiler/core/utf8.crk")
        self.provider = SimpleNamespace(surface="exports", traits="impl", digest_of=lambda name: "fact")
        ir = SimpleNamespace(functions={self.fn.value: self.fn}, records={}, module_names=(),
                             made_names={}, binding_info={})
        self.module = SimpleNamespace(kept=SimpleNamespace(ir=ir), direct=(), reach=(self.path,),
                                      used={self.path: self.provider}, items={self.path: {"validate"}})

    def test_only_concrete_map_instances_observed_and_every_body_runs(self):
        checks = []
        checker = SimpleNamespace(current=self.fn, made_names={}, allocating=set(), _lowered=False)

        def check(current, body, iteration_root=None):
            current.current.attrs["visits"] = current.current.attrs.get("visits", 0) + 1
            return 7

        with patch.object(Checker, "block", check), _profile_bodies(Path("/app"), Path("/compiler"), checks):
            Checker.block(checker, self.fn.children)
            checker._lowered = True
            for _ in range(2):
                self.assertEqual(Checker.block(checker, self.fn.children), 7)
            self.fn.token.file = "/compiler/core/sort_by.crk"
            Checker.block(checker, self.fn.children)
        self.assertEqual(self.fn.attrs["visits"], 4)
        self.assertEqual(len(checks), 2)
        self.assertNotEqual(checks[0]["before"], checks[0]["after"])
        self.assertEqual(checks[0]["after"], checks[1]["before"])

    def test_dependencies_and_results_change_independently(self):
        body = dict(instance="get(Place)", function=self.fn.value, cpu_ns=1000000,
                    before="input", after="output", allocating=False)
        one = trace.snapshot(self.module, [body.copy()])
        self.provider.digest_of = lambda name: "changed origin"
        two = trace.snapshot(self.module, [body.copy()])
        self.assertEqual(trace.compare(one, two), ["providers"])
        self.fn.token.line += 1
        three = trace.snapshot(self.module, [body.copy()])
        self.assertEqual(trace.compare(two, three), ["lowered"])
        four = deepcopy(three)
        four["checks"].append(body)
        self.assertEqual(trace.compare(three, four), ["requests"])
        self.assertFalse(trace.compare(one, deepcopy(one)))
        run = {"map_body_trace": {"new": one, "old": two}}
        lines = trace.describe({"projects": {"kv": {"candidate": [run]}}})
        self.assertIn("| candidate | 1 | 1 / 1.000 | 1 / 1.000 | `get__ct_1` (1.000 / 1.000) | providers |", lines)
