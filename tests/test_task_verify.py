"""Pruning must preserve the identity and signature of each reachable worker."""
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import unittest

from crank_lang.backends.shared.backend_arena import reached_program
from crank_lang.frontend.frontend import Ty
from crank_lang.ir.ir_verify import IRInvariantError
from crank_lang.ir.pass_verify import nodes, pruned_functions, task_handles, verification
from tools.checks.conformance import checked


class TaskVerificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with verification("direct-wasm"):
            cls.source = checked(Path(__file__).parent / "pass/task-closure-scalar-ref.crk")

    def setUp(self):
        self.after = deepcopy(reached_program(self.source))
        self.first, self.second = [node for node in nodes(self.after.functions["work"].children)
                                   if "task_spawn" in node.attrs]

    def rejected(self, reason):
        with self.assertRaises(IRInvariantError) as caught:
            pruned_functions(self.source, self.after, "task pruning", target="direct-wasm")
        diagnostic = caught.exception.diagnostic
        self.assertIn("task pruning [direct-wasm]", diagnostic.message)
        self.assertIn(reason, diagnostic.message)
        self.assertGreater(diagnostic.token.line, 0)

    def test_live_and_pruned_task_owners(self):
        pruned_functions(self.source, self.after, "task pruning")
        # A second root set only retains the worker and its normal dependencies.
        worker = self.first.attrs["callee"]
        functions = dict(self.source.functions)
        del functions["main"]
        functions[worker] = deepcopy(functions[worker])
        functions[worker].attrs["c_export"] = "worker"
        library = replace(self.source, functions=functions)
        subset = reached_program(library)
        self.assertNotIn("work", subset.functions)
        self.assertFalse(subset.task_functions)
        pruned_functions(library, subset, "task pruning")

    def test_incomplete_or_extra_table(self):
        self.after.task_functions.remove("work")
        self.rejected("task table disagrees")
        self.after.task_functions.update(("work", "main"))
        self.rejected("task table disagrees")

    def test_same_signature_retarget(self):
        self.first.children[0].value = self.first.attrs["callee"] = self.second.attrs["callee"]
        self.rejected("pruning changed a task identity or worker")

    def test_lost_shared_parameter(self):
        worker = self.after.functions[self.first.attrs["callee"]]
        param = worker.attrs["params"][-1]
        param.attrs["readonly"] = not param.attrs.get("readonly")
        self.rejected("pruning changed")

    def test_worker_carriers(self):
        worker = self.after.functions[self.first.attrs["callee"]]
        param = worker.attrs["params"][0]
        param.attrs["mutable"] = True
        self.rejected("wrong borrow mode")
        param.attrs.update(mutable=False, type=Ty("bool"))
        self.rejected("parameter type")
        worker.attrs["return"] = Ty("bool")
        self.rejected("signature disagrees")

    def test_bad_spawn_metadata_fails_at_binding(self):
        for meta in ((), ("a", True), ("a", -1), ("b", 1), ("a", self.second.attrs["task_spawn"][1])):
            with self.subTest(meta=meta), self.assertRaisesRegex(IRInvariantError, "task spawn identity"):
                self.first.attrs["task_spawn"] = meta
                task_handles(self.after, "task binding", table=False)

    def test_stale_join_after_pruning(self):
        join = next(n for n in nodes(self.after.functions["work"].children) if "task_join" in n.attrs)
        join.attrs["task_join"] = 99999
        self.rejected("different or missing spawn")
