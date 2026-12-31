"""Observations used by the private-edit design's specialization stop rule."""

from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

from crank_lang.incremental.module_unit import CheckedModule
from tools.profiling.trace_kv_specialization import ROOT, trace_edits, trace_project


def utf8_read(report):
    return next(row for row in report["imported_memory_reads"]
                if row["template_file"] == "map.crk" and "append" in row["instance"]
                and "Place" in row["instance"] and row["callee_file"] == "utf8.crk"
                and row["callee"] == "validate")


def comparator(report):
    return next(row for row in report["closure_literals"]
                if row["template_file"] == "sort_by.crk" and row["template"] == "unstable")


class KVSpecializationTraceTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = trace_edits()["cases"]

    def test_imported_fact_is_observed_during_generic_analysis(self):
        actual = utf8_read(self.cases["baseline"])
        self.assertFalse(actual["memory"]["unknown_foreign"])

        # Perturb just the inferred input after the exporter infers it.
        # The tool must report the summary the analysis reads, even when the
        # declaration going through take and the concrete instance stay fixed.
        infer = CheckedModule._infer

        def infer_with_changed_fact(module, *args):
            infer(module, *args)
            if module.path.name == "utf8.crk":
                name = next(name for name in module.imported if module.stable(name) == "validate")
                facts = module.imported[name]
                module.imported[name] = replace(facts, memory=replace(facts.memory, unknown_foreign=True))

        with patch.object(CheckedModule, "_infer", infer_with_changed_fact):
            perturbed = trace_project(ROOT / "applications" / "kv" / "main.crk")
        self.assertIsNone(perturbed["diagnostic"])
        changed = utf8_read(perturbed)
        self.assertEqual(changed["declaration_sha256"], actual["declaration_sha256"])
        self.assertEqual(changed["instance"], actual["instance"])
        self.assertEqual(changed["memory"], {**actual["memory"], "unknown_foreign": True})

    def test_caller_body_and_capture_are_reported_for_imported_sort(self):
        before, after = (comparator(self.cases[case]) for case in ("baseline", "reversed"))
        self.assertEqual(before["template_sha256"], after["template_sha256"])
        self.assertEqual(before["arguments"], after["arguments"])
        original, = before["literals"]
        reversed_body, = after["literals"]
        self.assertNotEqual(original["body_sha256"], reversed_body["body_sha256"])
        self.assertEqual(original["target"], reversed_body["target"])
        self.assertEqual(reversed_body["resolved_captures"], [
            {"name": "names", "mode": "ref", "type": "Buffer(u8)"},
        ])

        failed = self.cases["missing_capture"]
        self.assertEqual(failed["diagnostic"], "E235")
        rejected, = comparator(failed)["literals"]
        self.assertEqual(rejected["body_sha256"], reversed_body["body_sha256"])
        self.assertEqual(rejected["written_captures"], [{"name": "missing", "mode": "ref"}])
        self.assertEqual(rejected["diagnostic"], "E235")
        self.assertNotIn("target", rejected)
        self.assertEqual(failed["imported_memory_reads"], [])

    def test_unrelated_and_restored_edits_reproduce_the_baseline(self):
        self.assertIsNone(self.cases["baseline"]["diagnostic"])
        self.assertEqual(self.cases["baseline"], self.cases["unrelated"])
        self.assertEqual(self.cases["baseline"], self.cases["restored"])

    def test_warm_comparator_reuses_names_and_still_rechecks_literals(self):
        warm = trace_edits(warm=True)
        self.assertEqual(warm["format"], "crank.kv-specialization-warm.v1")
        cases = warm["cases"]
        self.assertFalse(cases["baseline"]["selection_reused"])
        for name in ("unrelated", "reversed", "restored"):
            self.assertTrue(cases[name]["selection_reused"])
        for name, row in cases.items():
            fresh = self.cases.get(name, self.cases["baseline"])
            self.assertEqual(row["diagnostic"], fresh["diagnostic"])
            if name == "missing_capture":
                self.assertEqual(row["verified"], "diagnostics")
                continue
            self.assertEqual(row["verified"], "canonical_ir")
            self.assertGreater(row["instances"], 0)
            self.assertGreater(row["reached_declarations"], 0)
            self.assertLessEqual(row["reached_declarations"], row["available_declarations"])
            self.assertEqual(utf8_read(row)["memory"], utf8_read(fresh)["memory"])
            literal, = comparator(row)["literals"]
            expected, = comparator(fresh)["literals"]
            self.assertEqual(literal["resolved_captures"], expected["resolved_captures"])
            self.assertEqual(literal["body_sha256"], expected["body_sha256"])
