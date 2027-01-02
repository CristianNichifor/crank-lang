"""Measure selection on synthetic lowered programs. No backend or test runner needed."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Node, Token
from crank_lang.ir.ir import ProgramIR
from crank_lang.tooling import selection_shadow as shadow
from crank_lang.tooling.run_tests import cases, failure_line


TOKEN = Token("name", "f", 0, 1, 1, 1, "main.crk")


def call(name):
    return Node("call", TOKEN, children=[Node("name", TOKEN, name)])


def fn(name, *body):
    return Node("fn", TOKEN, name, list(body))


class ShadowSelectionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.entry = self.root / "main.crk"
        self.path = self.root / "shadow.json"
        self.compiler = self.enterContext(patch.object(shadow, "compiler_digest", return_value="compiler"))
        self.leaf = Node("literal", TOKEN, 12)
        tests = [fn("one", call("middle")), fn("two", call("stable"))]
        functions = [*tests, fn("middle", call("leaf")), fn("leaf", self.leaf), fn("stable")]
        self.ir = ProgramIR(functions={f.value: f for f in functions}, tests=tests)
        self.cases = cases(tests, str(self.entry))

    def measure(self, failed=(), **kwargs):
        result = shadow.record(self.path, self.ir, self.entry, self.cases, failed, **kwargs)
        self.assertEqual(json.loads(self.path.read_text()), result)
        self.assertEqual(result["executed"], [c.name for c in self.cases])
        return result

    def test_change_reversal_and_recursive_graph(self):
        self.ir.functions["leaf"].children.append(call("middle"))
        self.assertEqual(self.measure()["selected"], ["one", "two"])
        self.assertEqual(self.measure()["selected"], [])
        self.leaf.value = 13
        changed = self.measure()
        self.assertEqual(changed["selected"], ["one"])
        self.assertEqual(changed["tests"][0]["dependencies"], ["leaf", "middle", "one"])
        self.leaf.value = 12
        self.assertEqual(self.measure()["selected"], ["one"])
        self.ir.functions["middle"].children = [call("stable")]
        self.assertEqual(self.measure()["selected"], ["one"])
        self.leaf.value = 42
        self.assertEqual(self.measure()["selected"], [])

    def test_unknown_external_and_indirect_edges_are_always_selected(self):
        for target in ("host_file_read", "unclassified_builtin", "stable"):
            with self.subTest(target=target):
                use = call(target)
                if target == "stable": use.attrs["indirect"] = True
                self.ir.functions["leaf"].children = [use]
                self.measure()
                self.assertEqual(self.measure()["selected"], ["one"])
        self.ir.functions["leaf"].children = [Node("static_table", TOKEN, "coefficients")]
        self.measure()
        self.assertEqual(self.measure()["selected"], ["one"])

    def test_keep_only_task_callers_and_recheck_after_last_spawn_removed(self):
        self.measure()
        self.ir.task_functions.add("middle")
        self.assertEqual(self.measure()["selected"], ["one"])
        same = self.measure()
        self.assertEqual(same["selected"], ["one"])
        self.assertIn("task", same["tests"][0]["always"])
        self.assertEqual(same["tests"][1]["reason"], "unchanged")
        self.ir.task_functions.clear()
        self.assertEqual(self.measure()["selected"], ["one"])
        self.assertEqual(self.measure()["selected"], [])
        self.ir.functions["middle"].children[0].attrs["task_spawn"] = ("handle", 1)
        self.measure()
        self.assertEqual(self.measure()["selected"], ["one"])
        self.ir.task_functions.add("missing")
        self.assertEqual(self.measure()["reason"], "unsupported")

    def add_closures(self):
        for i, kind in enumerate(("type", "enum")):
            signature, env = f"ClosureFn_{i}", f"ClosureEnv_{i}"
            self.ir.records[signature] = Node(kind, TOKEN, signature, attrs={"closure_value": True})
            self.ir.records[env] = Node("type", TOKEN, env)
            self.ir.closure_environments[signature] = (env,)
            for role in ("body", "make", "call"):
                name = f"closure_{role}_{i}"
                self.ir.functions[name] = fn(name)

    def test_closure_creation_dispatch_and_environment_invalidation(self):
        self.add_closures()
        for helper in ("closure_entry_0", "closure_call_0_only_0", "closure_make_1", "closure_body_1"):
            with self.subTest(helper=helper):
                self.ir.functions[helper] = fn(helper)
                self.ir.functions["middle"].children = [call(helper)]
                self.measure()
                warm = self.measure()
                self.assertEqual(warm["selected"], ["one"])
                self.assertIn("closure", warm["tests"][0]["always"])
                self.assertEqual(warm["tests"][1]["reason"], "unchanged")
        self.ir.functions["middle"].children.clear()
        self.assertEqual(self.measure()["selected"], ["one"])
        self.assertEqual(self.measure()["selected"], [])
        self.ir.records["ClosureEnv_0"].children.append(Node("field", TOKEN, "new_capture"))
        self.assertEqual(self.measure()["reason"], "context")
        self.ir.closure_environments["ClosureFn_1"] = ("ClosureEnv_0",)
        self.assertEqual(self.measure()["reason"], "unsupported")

    def test_incomplete_or_unrecognized_closure_metadata_falls_back(self):
        self.add_closures()
        for table in ({}, {"ClosureFn_0": ["ClosureEnv_0"], "ClosureFn_1": ("ClosureEnv_1",)},
                      {"ClosureFn_0": ("missing",), "ClosureFn_1": ("ClosureEnv_1",)}):
            with self.subTest(table=table), patch.object(self.ir, "closure_environments", table):
                self.assertEqual(self.measure()["reason"], "unsupported")
        self.ir.functions.pop("closure_body_0")
        self.assertEqual(self.measure()["reason"], "unsupported")
        self.assertEqual(self.measure()["selected"], ["one", "two"])

    def test_failed_or_unclassified_observation_is_never_hidden(self):
        self.measure()
        error = failure_line(self.cases[1], "trap", "interpreter")
        self.leaf.value = 33
        changed = self.measure([failure_line(self.cases[0], "trap", "interpreter"), error])
        self.assertEqual(changed["selected"], ["one"])
        self.assertEqual(changed["missed_failures"], [error])
        self.assertEqual(self.measure()["reason"], "previous-failure")
        self.assertEqual(self.measure(["unknown"])["missed_failures"], ["unknown"])

    def test_context_inventory_and_foreign_invalidation(self):
        self.measure()
        self.compiler.return_value = "updated"
        self.assertEqual(self.measure()["reason"], "context")
        self.assertEqual(self.measure(steps=123)["reason"], "context")
        self.assertEqual(self.measure(steps=123, memory_limit=42)["reason"], "context")
        self.ir.records["State"] = Node("record", TOKEN, "State")
        self.assertEqual(self.measure(steps=123, memory_limit=42)["reason"], "context")
        self.cases.pop()
        self.ir.tests.pop()
        self.assertEqual(self.measure(steps=123, memory_limit=42)["reason"], "inventory")
        self.ir.c_inputs = (object(),)
        self.assertEqual(self.measure()["reason"], "foreign")
        self.assertEqual(self.measure()["selected"], ["one"])
        self.ir.c_inputs = ()
        self.ir.closure_environments["unknown"] = {}
        self.assertEqual(self.measure()["reason"], "unsupported")

    def test_warm_report_is_parsed_once_and_rechecked_before_publication(self):
        self.measure()
        with patch.object(shadow.json, "loads", wraps=json.loads) as parse:
            report = shadow.record(self.path, self.ir, self.entry, self.cases, [])
            self.assertEqual(parse.call_count, 1)
        self.assertEqual(report["selected"], [])
        self.assertEqual(report["executed"], ["one", "two"])

        # A concurrent formatting-only rewrite still belongs to another writer.
        rewritten = self.path.read_bytes() + b" "
        compare = shadow._compare

        def intervene(*args):
            result = compare(*args)
            self.path.write_bytes(rewritten)
            return result

        with patch.object(shadow, "_compare", intervene), self.assertRaisesRegex(ValueError, "changed"):
            self.measure()
        self.assertEqual(self.path.read_bytes(), rewritten)
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_reject_partial_runs_foreign_reports_and_failed_publication(self):
        self.measure()
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            shadow.record(self.path, self.ir, self.entry, self.cases[:1], [])
        with self.assertRaises(ValueError):
            shadow.record(self.path, self.ir, self.root / "another.crk", self.cases, [])
        with patch.object(shadow.os, "replace", side_effect=OSError), self.assertRaises(ValueError):
            self.measure()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.root.iterdir()), [self.path])
        # Round-trip exact bytes, including CRLF on Windows.
        changed = before.replace(b"cold", b"tampered")
        self.assertNotEqual(changed, before)
        for content in (b"{}", b"data", changed, changed.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")):
            self.path.write_bytes(content)
            with self.assertRaises(ValueError): self.measure()
            self.assertEqual(self.path.read_bytes(), content)
