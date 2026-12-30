"""Label location-only differences in shadow selection without omitting tests."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Node, Token
from crank_lang.ir.ir import ProgramIR
from crank_lang.tooling import selection_shadow as shadow
from crank_lang.tooling.run_tests import cases


TOKEN = Token("name", "f", 0, 1, 1, 1, "main.crk")
MOVED = Token("name", "f", 40, 41, 5, 3, "main.crk")
OTHER_FILE = Token("name", "f", 0, 1, 1, 1, "other.crk")


def call(name):
    return Node("call", TOKEN, children=[Node("name", TOKEN, name)])


def fn(name, *body):
    return Node("fn", TOKEN, name, list(body))


class MovedDeclarationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.entry = Path(folder.name) / "main.crk"
        self.path = Path(folder.name) / "shadow.json"
        self.enterContext(patch.object(shadow, "compiler_digest", return_value="compiler"))
        tests = [fn("tasks", call("worker")), fn("closures", call("closure_call_0")), fn("pure", call("stable"))]
        helpers = [fn("worker"), fn("stable", Node("literal", TOKEN, 12)),
                   *(fn(f"closure_{role}_0") for role in ("body", "make", "call"))]
        self.ir = ProgramIR(functions={f.value: f for f in (*tests, *helpers)}, tests=tests)
        self.ir.task_functions.add("worker")
        self.ir.records["ClosureFn_0"] = Node("type", TOKEN, "ClosureFn_0", attrs={"closure_value": True})
        self.ir.records["ClosureEnv_0"] = Node("type", TOKEN, "ClosureEnv_0")
        self.ir.closure_environments["ClosureFn_0"] = ("ClosureEnv_0",)
        self.cases = cases(tests, str(self.entry))

    def measure(self):
        result = shadow.record(self.path, self.ir, self.entry, self.cases, [])
        self.assertEqual(json.loads(self.path.read_text()), result)
        # The report never controls execution: every case is always recorded.
        self.assertEqual(result["executed"], ["tasks", "closures", "pure"])
        self.assertEqual(result["missed_failures"], [])
        return result

    def test_moved_pure_test_stays_selected_and_is_labelled(self):
        cold = self.measure()
        self.assertEqual(cold["selected"], ["tasks", "closures", "pure"])
        self.assertTrue(all("change" not in row for row in cold["tests"]))
        warm = self.measure()
        self.assertEqual(warm["selected"], ["tasks", "closures"])
        self.assertEqual([row["reason"] for row in warm["tests"]], ["external", "external", "unchanged"])
        self.assertNotIn("change", warm["tests"][2])

        # Lines added to a neighbour shift the pure test and its dependency.
        self.ir.functions["pure"].token = self.ir.functions["stable"].token = MOVED
        moved = self.measure()
        self.assertEqual(moved["selected"], ["tasks", "closures", "pure"])
        self.assertEqual(moved["tests"][2]["reason"], "changed")
        self.assertEqual(moved["tests"][2]["change"], "moved")
        # Task and closure callers keep their own reason and get no label.
        self.assertIn("task", moved["tests"][0]["always"])
        self.assertIn("closure", moved["tests"][1]["always"])
        self.assertEqual([row["reason"] for row in moved["tests"][:2]], ["external", "external"])
        self.assertTrue(all("change" not in row for row in moved["tests"][:2]))
        self.assertEqual(self.measure()["selected"], ["tasks", "closures"])

    def test_content_and_file_differences_are_edits(self):
        self.measure()
        self.ir.functions["stable"].children[0].value = 13
        edited = self.measure()["tests"][2]
        self.assertEqual((edited["reason"], edited["change"]), ("changed", "edited"))
        # A move combined with an edit is an edit.
        self.ir.functions["stable"].token = MOVED
        self.ir.functions["stable"].children[0].value = 14
        self.assertEqual(self.measure()["tests"][2]["change"], "edited")
        self.ir.functions["stable"].token = OTHER_FILE
        other = self.measure()
        self.assertEqual(other["tests"][2]["change"], "edited")
        self.assertIn("pure", other["selected"])

    def test_shape_keeps_values_and_drops_only_node_positions(self):
        self.assertNotEqual(shadow._unlocated(fn("a", Node("literal", MOVED, 1)).dump()),
                            shadow._unlocated(fn("a", Node("literal", MOVED, 2)).dump()))
        self.assertEqual(shadow._unlocated(fn("a", Node("literal", MOVED, 1)).dump()),
                         shadow._unlocated(fn("a", Node("literal", TOKEN, 1)).dump()))
        # A value named like a position outside a node record is kept.
        self.assertEqual(shadow._unlocated({"line": 3, "items": [{"start": 1}]}), {"line": 3, "items": [{"start": 1}]})

    def test_report_without_shapes_gives_no_label(self):
        previous = self.measure()
        previous.pop("report_digest")
        for row in previous["tests"]: row.pop("shape")
        self.ir.functions["stable"].token = MOVED
        report = shadow._compare(str(self.entry.resolve()), self.ir, self.cases, [], None, None, previous)
        self.assertEqual(report["tests"][2]["reason"], "changed")
        self.assertNotIn("change", report["tests"][2])
        self.assertIn("pure", report["selected"])


if __name__ == "__main__":
    unittest.main()
