"""The application and kernel trials share the same hosted runners and artifact."""
from pathlib import Path
import unittest


WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/simd-scan.yml"
TEXT = WORKFLOW.read_text(encoding="utf-8")


class BulkScanWorkflowTests(unittest.TestCase):
    def test_pull_requests_cover_search_and_the_trial_drivers(self):
        paths = TEXT.split("    paths:\n", 1)[1].split("\npermissions:", 1)[0].splitlines()
        for path in ("applications/search/*.crk", "applications/search/matching/*.crk",
                     "applications/search/crank.toml", "benchmarks/simd-scan/search.crk",
                     "tests/test_ci_simd_bulk.py", "tools/bench/simd_timing.py"):
            self.assertIn("      - " + path, paths)
        for suffix in ("", "_source", "_inputs"):
            self.assertIn(f"      - tools/bench/simd_scan_search{suffix}.py", paths)
            self.assertIn(f"      - tests/test_simd_scan_search{suffix}.py", paths)

    def test_same_host_full_trials_and_nonempty_reports(self):
        self.assertIn("arch: [x64, arm64]", TEXT)
        self.assertIn("ubuntu-24.04-arm", TEXT)
        start = TEXT.index("if: github.event_name == 'pull_request' || inputs.wide")
        end = TEXT.index("\n      - ", start)
        step = [line.strip() for line in TEXT[start:end].splitlines()]
        for trial, report in (("wide", "wide.json"), ("app", "log-summary.json"), ("search", "search.json")):
            directory = f"simd-scan-code/{trial}"
            command = f'python3 -m tools.bench.simd_scan_{trial} --output {directory} --summary "$GITHUB_STEP_SUMMARY"'
            self.assertLess(step.index(command), step.index(f"test -s {directory}/{report}"))
        self.assertIn("name: simd-scan-code-${{ matrix.arch }}-", TEXT[end:])
        self.assertIn("path: simd-scan-code/", TEXT[end:])

    def test_search_fixture_runs_across_backends(self):
        step = TEXT.split("      - name: Check scan fixtures across backends\n", 1)[1]
        self.assertIn("github.event_name == 'pull_request' && matrix.arch == 'x64'", step)
        self.assertIn("./crank fmt --check benchmarks/simd-scan/search.crk", step)
        self.assertIn("./crank test benchmarks/simd-scan/search.crk --backend all", step)
