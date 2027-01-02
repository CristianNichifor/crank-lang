"""Scalar computations still visit both operands and run all exit checks."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Fault
from crank_lang.semantics import origins
from test_origin_phase import outcome, fault_facts
from tools.checks.conformance import checked


class ScalarPaths(unittest.TestCase):
    def compare(self, path):
        samples = []

        def observe(ir, **options):
            for fast in (False, True):
                analysis = origins.Origins(ir)
                if not fast: analysis.scalar_names = frozenset()
                with (patch.object(analysis, "view_value", wraps=analysis.view_value) as views,
                      patch.object(analysis, "wait", wraps=analysis.wait) as waits,
                      patch.object(analysis, "block", wraps=analysis.block) as blocks):
                    samples.append((outcome(analysis), views.call_count, waits.call_count,
                                    sum(not call.args[0] for call in blocks.call_args_list)))
            origins.Origins(ir).run()

        with patch.object(origins, "analyze_origins", observe):
            try: checked(path)
            except Fault as fault:
                if not samples: raise
                self.assertEqual(fault_facts(fault), samples[0][0])
        reference, fast = samples
        self.assertEqual(fast[0], reference[0])
        return reference, fast

    def test_scalar_arms_avoid_type_queries_and_empty_fallback_blocks(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "main.crk"
            branches = "".join(f"if index == {i} {{ let value = cell.n + {i} return value }}\n" for i in range(24))
            path.write_text("type Cell { n: i32 }\nfn choose(index: i32, cell: ref Cell) -> i32 {\n"
                            + branches + "return cell.n }\n")
            reference, fast = self.compare(path)
            self.assertIsInstance(fast[0][0], dict)
            self.assertGreaterEqual(reference[1] - fast[1], 48)
            self.assertGreaterEqual(reference[2] - fast[2], 48)
            self.assertEqual(fast[3], 0)

    def test_conditional_scalar_return_keeps_right_operand_write_checks(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "main.crk"
            path.write_text("""
fn pop(xs: mut Buffer(i32)) -> i32 { return buffer.pop(mut xs) catch 0 }
fn run(flag: bool, xs: mut Buffer(i32)) -> i32 {
    let part = xs[0..2]
    if flag { return 1 + pop(mut xs) + part[0] }
    return 0
}
""")
            _, fast = self.compare(path)
            self.assertEqual(fast[0][0], "E172")

    def test_views_redirects_and_diagnostics_match_general_checks(self):
        for name, code in (
                ("pass/view-redirects", None),
                ("pass/task-arena-owners", None),
                ("reject/view-moves-raw", "E371"),
                ("reject/scalar-argument-redirected-slice", "E172"),
                ("reject/stored-view-lent-number", "E171"),
                ("reject/defer-owner-view", "E172")):
            with self.subTest(name=name):
                _, fast = self.compare(Path(__file__).parent / (name + ".crk"))
                if code: self.assertEqual(fast[0][0], code)
                else: self.assertIsInstance(fast[0][0], dict)
