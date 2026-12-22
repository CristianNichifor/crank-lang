"""Semantic controls for the source-shape inventory. Optimizations may improve."""
import json
import unittest

from tools.checks.rule_inventory.run import BASELINE, compare, inventory, programs


class RuleInventoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rows = inventory()
        cls.baseline = json.loads(BASELINE.read_text(encoding="utf-8"))

    def test_inventory_matches_source_list_and_diffs_report_only_changes(self):
        names = [name for name, _ in programs()]
        self.assertCountEqual(names, self.rows.keys())
        self.assertCountEqual(names, self.baseline.keys())
        self.assertEqual(compare(self.rows, self.rows), {})
        changed = dict(self.rows, extra={})
        with self.assertRaises(ValueError):
            compare(self.rows, changed)
        changed = {**self.rows, "dispatch/nested": {"error": "example"}}
        self.assertEqual(list(compare(self.rows, changed)), ["dispatch/nested"])

    def test_outputs_and_rejections(self):
        expected = {"loop": "0 131", "offset": "66 0", "split": "4 2", "dispatch": "42"}
        required = {"split/overlap": "E112"}
        for name, row in self.rows.items():
            with self.subTest(case=name):
                if name in required:
                    self.assertEqual(row.get("error"), required[name])
                elif "error" in row:
                    self.assertEqual(name, "split/nonlinear")
                    self.assertEqual(row, self.baseline[name])
                else:
                    self.assertEqual(row["output"], [expected[name.split("/")[0]]])
                    self.assertGreater(row["interpreter_steps"], 0)

    def test_borrowed_argument_keeps_its_slice_check(self):
        case = self.rows["dispatch/borrowed"]
        self.assertEqual((case["emitted"], case["proven"]), (1, 0))
        self.assertEqual(case["kept"][0]["kind"], "slice read")

    def test_insufficient_guard_retains_the_element_check(self):
        weak = self.rows["offset/too_weak"]
        self.assertEqual((weak["emitted"], weak["proven"]), (1, 0))
        self.assertEqual(weak["kept"][0]["kind"], "slice read")
        self.assertTrue(weak["kept"][0]["missing"])
        for name in ("loop/direct", "loop/negated", "offset/direct", "offset/left_nested", "offset/right_nested"):
            self.assertEqual((self.rows[name]["emitted"], self.rows[name]["proven"]), (0, 1))
