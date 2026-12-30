"""Batched test dependencies agree with independent walks over lowered programs."""
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Node, Token
from crank_lang.ir.ir import ProgramIR
from crank_lang.semantics.host_uses import HostUses
from crank_lang.tooling import selection_shadow as shadow
from crank_lang.tooling.run_tests import cases


TOKEN = Token("name", "f", 0, 1, 1, 1, "main.crk")


def function(name, *targets):
    calls = [Node("call", TOKEN, children=[Node("name", TOKEN, target)]) for target in targets]
    return Node("fn", TOKEN, name, calls)


def program(tests, helpers):
    return ProgramIR(functions={f.value: f for f in tests + helpers}, tests=tests)


class SharedDependencies(unittest.TestCase):
    def test_cycles_and_late_arrivals_across_groups(self):
        helpers = [function("a", "b", "c"), function("b", "a", "d"), function("c", "d"),
                   function("d", "d"), function("e", "f"), function("f", "b")]
        tests = [function(f"test_{i}", ("a", "e", "c", "d")[i % 4]) for i in range(130)]
        tests[0].children.append(Node("function_ref", TOKEN, "e"))
        ir = program(tests, helpers)
        graph = HostUses(ir)
        roots = [test.value for test in tests]
        expected = [sorted(graph.reachable([root])) for root in roots]
        self.assertEqual(list(shadow._dependencies(HostUses(ir), roots)), expected)
        self.assertEqual(list(shadow._dependencies(HostUses(ir), [])), [])
        self.assertEqual(list(shadow._dependencies(HostUses(ir), roots[:1] * 2)), expected[:1] * 2)

    def test_single_walk_for_many_callers_of_a_chain(self):
        tests = [function(f"test_{i}", "f0") for i in range(48)]
        helpers = [function(f"f{i}", f"f{i+1}") for i in range(30)] + [function("f30")]
        ir = program(tests, helpers)
        graph = HostUses(ir)
        with patch.object(graph, "direct", wraps=graph.direct) as direct:
            rows = list(shadow._dependencies(graph, [test.value for test in tests]))
            self.assertEqual(direct.call_count, len(ir.functions))
        for test, row in zip(tests, rows, strict=True):
            self.assertEqual(row, sorted([test.value] + [helper.value for helper in helpers]))

    def test_effects_and_reversal_stay_local_to_callers(self):
        tests = [function("first", "shared"), function("stable"), function("last", "shared")]
        leaf = function("leaf")
        ir = program(tests, [function("shared", "leaf"), leaf])
        selected = cases(tests, "main.crk")

        def measure(previous):
            return shadow._compare("main.crk", ir, selected, [], None, None, previous)

        with patch.object(shadow, "_context", return_value="context"):
            before = measure(None)
            leaf.children = function("leaf", "host_file_read").children
            ir.task_functions.add("shared")
            changed = measure(before)
            self.assertEqual(changed["selected"], ["first", "last"])
            self.assertEqual([row["always"] for row in changed["tests"]], [["files", "task"], [], ["files", "task"]])
            leaf.children.clear()
            ir.task_functions.clear()
            restored = measure(changed)
            self.assertEqual(restored["selected"], ["first", "last"])
            self.assertEqual(measure(restored)["selected"], [])
            del ir.functions["last"]
            fallback = measure(restored)
            self.assertEqual(fallback["reason"], "unsupported")
            self.assertEqual(fallback["selected"], ["first", "stable", "last"])

    def test_module_and_lock_changes_reset_every_group_even_on_undo(self):
        tests = [function(f"test_{i}", "shared") for i in range(65)]
        ir = program(tests, [function("shared")])
        selected = cases(tests, "main.crk")
        previous = None
        with patch.object(shadow, "compiler_digest", return_value="compiler"):
            for modules, lock in [((), None), (("util",), None), (("util",), "pinned"), (("util",), None), ((), None)]:
                ir.module_names, ir.lock_sha256 = modules, lock
                changed = shadow._compare("main.crk", ir, selected, [], None, None, previous)
                self.assertEqual(changed["reason"], "cold" if previous is None else "context")
                self.assertEqual(changed["selected"], [case.name for case in selected])
                previous = shadow._compare("main.crk", ir, selected, [], None, None, changed)
                self.assertEqual(previous["selected"], [])
