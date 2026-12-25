"""Contracts for the per-function compiler-work report."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tools.profiling import profile_compiler_work as work

ROOT = Path(__file__).resolve().parents[1]
INPUT = ROOT / "examples/expression-evaluator.crk"

GENERIC = """
fn pick(comptime T: Type, left: T, right: T, first: bool) -> T {
    if first { return left }
    return right
}

fn unused(comptime T: Type, value: T) -> T { return value }

fn twice(value: i32) -> i32 { return value + value }

export fn main() -> i32 {
    let small = pick(i32, 1, 2, true)
    let again = pick(i32, 3, 4, false)
    let wide = pick(i64, 5, 6, true)
    if wide == 5 { return twice(small) + again }
    return 0
}
"""


class CompilerWorkReportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = work.run(INPUT, repeat=2)
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.generic_path = Path(temp.name) / "generic.crk"
        cls.generic_path.write_text(GENERIC)
        cls.generic = work.run(cls.generic_path, repeat=1, base=Path(temp.name))

    def test_report_is_deterministic_and_has_no_host_paths_or_clocks(self):
        report = self.report
        self.assertEqual(report["format"], work.FORMAT)
        self.assertEqual(report["input"], "examples/expression-evaluator.crk")
        self.assertEqual(report["checks"], {"measurements": 2, "repeatable": True,
                                            "matches_uninstrumented_c": True,
                                            "visits_conserved": True})
        text = work.dumps(report)
        self.assertNotIn(str(ROOT), text)
        self.assertNotIn("_ns", text)
        self.assertEqual(work.dumps(work.run(INPUT, repeat=1)).replace(
            '"measurements": 1', '"measurements": 2').replace(
            '"repeatable": false', '"repeatable": true'), text)

    def test_every_visit_is_in_exactly_one_row(self):
        self.assert_visits_are_conserved(self.report)
        # Only copies of a template are checked again, and the program above has none.
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "generic.crk"
            source.write_text(GENERIC, encoding="utf-8")
            report = work.run(source, repeat=1)
        self.assertGreater(report["totals"]["passes"]["specialization checking"]["visits"], 0)
        self.assert_visits_are_conserved(report)

    def assert_visits_are_conserved(self, report):
        passes = report["totals"]["passes"]
        rows = report["functions"] + report["tests"]
        checking = sum(row["checking"]["visits"] for row in rows)
        lowered = sum(row["specialization"]["visits"] for row in report["instances"])
        rechecked = sum(row["specialization_checking"]["visits"] for row in report["instances"])
        other = {}
        for key, slot in report["other_visits"].items():
            name = key.split("/", 1)[0]
            other[name] = other.get(name, 0) + slot["visits"]
        self.assertEqual(checking + other.get("checking", 0), passes["checking"]["visits"])
        self.assertEqual(lowered + other.get("specialization", 0), passes["specialization"]["visits"])
        self.assertEqual(rechecked + other.get("specialization checking", 0),
                         passes.get("specialization checking", {"visits": 0})["visits"])
        for name, slot in passes.items():
            self.assertEqual(sum(slot["by_kind"].values()), slot["visits"], name)
            self.assertLessEqual(slot["unique_nodes"], slot["visits"], name)
        self.assertEqual(set(passes["specialization"]["by_kind"]), {"lower"})
        self.assertLessEqual(set(passes["checking"]["by_kind"]), {"expr", "stmt"})
        for row in rows:
            self.assertLessEqual(row["checking"]["unique_nodes"], row["checking"]["visits"], row["name"])
            # A checker visit is of a node of that declaration: never more nodes than it has.
            self.assertLessEqual(row["checking"]["unique_nodes"], row["ast_nodes"], row["name"])

    def test_output_bytes_count_each_definition_once(self):
        totals = self.report["totals"]
        per_function = sum(row["c_bytes"] for row in self.report["instances"])
        self.assertEqual(per_function, totals["c_function_bytes"])
        self.assertEqual(totals["c_function_bytes"] + totals["c_unattributed_bytes"],
                         totals["c_source_bytes"])
        self.assertGreater(totals["c_unattributed_bytes"], 0)
        for row in self.report["instances"]:
            self.assertEqual(row["c_bytes"] > 0, row["c_emitted"], row["name"])
        emitted = sum(1 for row in self.report["instances"] if row["c_emitted"])
        self.assertEqual(emitted, totals["instances_emitted"])
        self.assertTrue(0 < emitted <= totals["instances"])
        self.assertEqual(sum(row["c_bytes"] for row in self.report["functions"])
                         + sum(row["c_bytes"] for row in self.report["instances"] if row["source"] is None),
                         totals["c_function_bytes"])
        # The total is the compiler's own emission of the same input.
        from crank_lang.backends.c.backend import CBackend
        from tools.bench.benchmark_semantic_session import compile_fresh_stable
        source, _ = CBackend(compile_fresh_stable(INPUT), profile="hosted").generate()
        self.assertEqual(len(source.encode()), totals["c_source_bytes"])

    def test_instances_and_totals_agree_with_rows(self):
        report, totals = self.report, self.report["totals"]
        names = [row["name"] for row in report["instances"]]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(totals["instances"], len(names))
        self.assertEqual(totals["ir_nodes"], sum(row["ir_nodes"] for row in report["instances"]))
        self.assertEqual(totals["ast_nodes"],
                         sum(row["ast_nodes"] for row in report["functions"] + report["tests"]))
        claimed = [name for row in report["functions"] + report["tests"] for name in row["instances"]]
        self.assertEqual(sorted(claimed), sorted(names))
        for row in report["functions"]:
            self.assertEqual(row["specialized_instances"], len(row["instances"]), row["name"])
        self.assertEqual(totals["functions_checked"],
                         sum(1 for row in report["functions"] + report["tests"] if row["checking"]["visits"]))

    def test_generic_function_has_one_instance_per_argument_list(self):
        rows = {row["name"]: row for row in self.generic["functions"]}
        pick = rows["pick"]
        self.assertTrue(pick["generic"])
        self.assertEqual(pick["specialized_instances"], 2)   # i32 twice, i64 once
        self.assertEqual(rows["unused"]["specialized_instances"], 0)
        self.assertEqual(rows["unused"]["c_bytes"], 0)
        self.assertEqual(rows["twice"]["specialized_instances"], 1)
        self.assertFalse(rows["twice"]["generic"])
        instances = {row["name"]: row for row in self.generic["instances"]}
        arguments = sorted(tuple(instances[name]["comptime_arguments"]) for name in pick["instances"])
        self.assertEqual(arguments, [("T=i32",), ("T=i64",)])
        self.assertEqual(instances["twice"]["comptime_arguments"], [])
        self.assertEqual(self.generic["totals"]["specialized_instances"], 2)
        self.assertEqual(pick["c_bytes"], sum(instances[name]["c_bytes"] for name in pick["instances"]))
        self.assertEqual(self.generic["input"], "generic.crk")

    def test_count_nodes_counts_a_shared_node_once(self):
        from crank_lang.frontend.frontend import Node, Token
        token = Token("name", "x", 0, 1, 1, 1)
        shared = Node("name", token, "x")
        root = Node("call", token, "f", [shared, shared], {"body": [shared], "fields": {"a": Node("int", token, 1)}})
        self.assertEqual(work.count_nodes(root), 3)

    def test_instrumentation_is_removed_after_a_measurement_and_a_failure(self):
        from crank_lang.frontend.frontend import Checker
        from crank_lang.ir.ir import Lowerer
        before = (Checker._expr, Checker.stmt, Lowerer.node, Lowerer.lower)
        with tempfile.TemporaryDirectory() as directory:
            bad = Path(directory) / "bad.crk"
            bad.write_text("export fn main() -> i32 { return missing }\n")
            with self.assertRaises(work.WorkError):
                work.measure(bad, base=Path(directory))
        self.assertEqual((Checker._expr, Checker.stmt, Lowerer.node, Lowerer.lower), before)
        self.assertTrue(all(fn.__module__.startswith("crank_lang.") for fn in before))

    def test_cli_writes_identical_reports_and_refuses_to_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            outputs = [Path(directory) / "a.json", Path(directory) / "b.json"]
            for output in outputs:
                result = subprocess.run(
                    [sys.executable, str(ROOT / "tools/profiling/profile_compiler_work.py"),
                     str(INPUT), "--output", str(output), "--repeat", "1"],
                    cwd=ROOT, capture_output=True, text=True, timeout=300)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(outputs[0].read_bytes(), outputs[1].read_bytes())
            self.assertEqual(json.loads(outputs[0].read_text())["totals"], dict(self.report["totals"]))
            again = subprocess.run(
                [sys.executable, str(ROOT / "tools/profiling/profile_compiler_work.py"),
                 str(INPUT), "--output", str(outputs[0])],
                cwd=ROOT, capture_output=True, text=True, timeout=60)
            self.assertNotEqual(again.returncode, 0)
            self.assertIn("already exists", again.stderr)


if __name__ == "__main__":
    unittest.main()
