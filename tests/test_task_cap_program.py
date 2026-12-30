"""Check the generated task cap programs without building or timing them."""
import unittest

from crank_lang.frontend.frontend import compile_source
from tools.bench import task_scaling as scaling


class TaskCapProgramTests(unittest.TestCase):
    def test_selectors_are_distinct_single_bytes_and_opt_in(self):
        selectors = set(scaling.CAP_CASES.values())
        self.assertEqual(len(selectors), 12)
        existing = scaling.program(4), scaling.program(4, placement=True)
        for selector in selectors:
            self.assertEqual(len(selector.encode()), 1)
            for program in existing:
                self.assertNotIn(f"'{selector}' {{", program)

    def test_each_executor_checks_and_reports_the_policy_it_uses(self):
        drains = {"uniform": "shared", "prefix": "shared_uneven", "spread": "shared_spread"}
        self.assertEqual(set(scaling.CAP_CASES),
                         {(placement, cap) for placement in drains for cap in (None, 64, 128, 256)})
        for threads in scaling.THREADS:
            source = scaling.program(threads, cap_sweep=True)
            with self.subTest(threads=threads):
                self.assertEqual(compile_source(source)[-1], [])
                executor = "task.parallel(host)" if threads else "task.sequential()"
                self.assertIn(f"let executor = {executor}", source)
            for (placement, cap), selector in scaling.CAP_CASES.items():
                with self.subTest(threads=threads, placement=placement, cap=cap):
                    start = f"'{selector}' {{"
                    self.assertEqual(source.count(start), 1)
                    body = source.partition(start)[2].partition("}")[0]
                    policy = "adaptive" if cap is None else "bounded"
                    args = f"65536, {threads or 1}" + ("" if cap is None else f", {cap}")
                    self.assertEqual([line.strip() for line in body.splitlines() if line.strip()], [
                        f"let jobs = try work.{policy}_batch({args})",
                        f"print(work.{policy}_grain({args}))",
                        f"print(try {drains[placement]}(executor, ref jobs))",
                    ])
