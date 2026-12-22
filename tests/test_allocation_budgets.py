"""Allocation budgets require evidence of a complete instrumented workload."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.checks.codegen_budgets import BudgetError, check_fixture, parse_budgets


FIXTURE = Path(__file__).parent / "fixtures" / "codegen-budgets" / "allocations.crk"
ZERO = "// codegen: native function=main allocs==0\nfn main() {}\n"


class AllocationBudgets(unittest.TestCase):
    def measure(self, source):
        with tempfile.TemporaryDirectory() as folder:
            fixture = Path(folder) / "main.crk"
            fixture.write_text(source)
            return check_fixture(fixture)

    def test_one_run_counts_all_domains_and_detects_regressions(self):
        from crank_lang.tooling import alloc_profile
        with patch.object(alloc_profile, "profile_native", wraps=alloc_profile.profile_native) as run:
            rows = check_fixture(FIXTURE)
            run.assert_called_once()
        self.assertEqual([(row["metric"], row["actual"], row["passed"]) for row in rows],
                         [("allocs", 3, True), ("system_allocs", 1, True), ("arena_allocs", 2, True)])
        source = FIXTURE.read_text().replace("0..2", "0..3").replace("system_allocs==1", "system_allocs==0")
        rows = self.measure(source)
        self.assertEqual([(row["actual"], row["passed"]) for row in rows], [(4, False), (1, False), (3, False)])

    def test_zero_needs_a_successful_profile(self):
        self.assertTrue(self.measure(ZERO)[0]["passed"])
        with self.assertRaisesRegex(BudgetError, "exited with status 7"):
            self.measure(ZERO.replace("main() {}", "main() -> i32 { return 7 }"))
        with patch("crank_lang.tooling.alloc_profile.build_native", return_value="unused"), \
                patch("crank_lang.tooling.alloc_profile.subprocess.run") as run:
            run.return_value.returncode = 0
            with self.assertRaisesRegex(BudgetError, "missing native allocation profile"):
                self.measure(ZERO)

    def test_no_execution_for_static_budgets(self):
        with patch("tools.checks.codegen_budgets.allocation_counts") as count:
            self.measure(ZERO.replace("allocs", "bounds"))
            count.assert_not_called()

    def test_requires_native_main(self):
        with self.assertRaisesRegex(BudgetError, "function=main"):
            parse_budgets(ZERO.replace("function=main", "function=helper"))
        with self.assertRaisesRegex(BudgetError, "unsupported metric"):
            parse_budgets(ZERO.replace("native", "direct-wasm"))
