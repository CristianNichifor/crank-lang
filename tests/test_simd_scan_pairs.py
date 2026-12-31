"""Offline checks for matched record scans, with no native builds or execution."""
import contextlib
import ctypes
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from tools.bench import simd_scan as scan
from tools.bench import simd_scan_pairs as pairs
from tests.test_simd_scan import mock_records


class MatchedRecordTests(unittest.TestCase):
    def test_orders_inputs_controls_and_preflight(self):
        for smoke, passes in ((True, 4), (False, 12)):
            libraries = {side: mock_records(Mock()) for side in pairs.SIDES}
            with self.subTest(smoke=smoke), patch.object(scan, "BUFFERS", ((131, True), (192, False))), \
                    patch.object(scan.time, "perf_counter_ns", side_effect=iter(range(5000))):
                report = pairs.measure(libraries, smoke)
            self.assertEqual(report["preflight_cases"], {"base": 903, "candidate": 903})
            self.assertEqual(len(report["cases"]), 4 if smoke else 20)
            for kind, orders in report["orders"].items():
                names = scan.RECORD_GROUPS[kind]
                self.assertEqual(len(orders), passes)
                for turn, order in enumerate(orders):
                    sides = pairs.SIDES[::-1] if turn % 2 else pairs.SIDES
                    self.assertEqual(order, [f"{side}/{name}" for name in scan.pass_order(names, turn)
                                             for side in sides])
                for name in names:
                    calls = [getattr(libraries[side], name).call_args_list for side in pairs.SIDES]
                    measured = (passes + 1) * sum(c["kind"] == kind for c in report["cases"])
                    self.assertEqual(calls[0][-measured:], calls[1][-measured:])
            for case in report["cases"]:
                self.assertEqual(tuple(case["rows"]), scan.RECORD_GROUPS[case["kind"]])
                for row in case["rows"].values():
                    self.assertEqual(row["base_ns"], [1] * passes)
                    self.assertEqual(row["candidate_ns"], [1] * passes)
                    self.assertEqual(row["paired_speedup"], 1)
                    self.assertEqual(row["candidate_wins"], 0)

    def test_median_of_paired_ratios_including_scalar(self):
        rows = pairs.paired_rows(["split_scalar"], 1024, {"base/split_scalar": [4, 8, 24, 32],
                                                         "candidate/split_scalar": [1, 4, 12, 8]})
        self.assertEqual(rows["split_scalar"]["paired_speedup"], 3)
        self.assertEqual(rows["split_scalar"]["candidate_wins"], 4)

    def test_counts_compare_against_the_same_width_within_each_revision(self):
        rows = pairs.paired_rows(["newline_128", "newline_count_128"], 1024, {
            "base/newline_128": [4, 8, 24, 32], "base/newline_count_128": [1, 4, 12, 8],
            "candidate/newline_128": [3, 5, 6, 8], "candidate/newline_count_128": [3, 5, 6, 8]})
        self.assertEqual(rows["newline_count_128"]["materialized_control"], "newline_128")
        self.assertEqual(rows["newline_count_128"]["materialized_over_count"], {"base": 3, "candidate": 1})
        self.assertNotIn("materialized_over_count", rows["newline_128"])

    def test_wrong_preflight_rejects_both_before_timing(self):
        for side in pairs.SIDES:
            libraries = {s: mock_records(Mock()) for s in pairs.SIDES}
            libraries[side].newline_scalar.side_effect = lambda a, n: 1
            with patch.object(scan.time, "perf_counter_ns") as timer, self.assertRaisesRegex(ValueError, "newline"):
                pairs.measure(libraries, True)
            timer.assert_not_called()

    def test_incorrect_timed_answer_is_rejected(self):
        libraries = {s: mock_records(Mock()) for s in pairs.SIDES}
        function = libraries["candidate"].split_256
        correct = function.side_effect
        seen = 0

        def bad(address, size):
            nonlocal seen
            if size == 131:
                seen += 1
            return correct(address, size) + int(seen > 1)

        function.side_effect = bad
        with patch.object(scan, "BUFFERS", ((131, True),)), self.assertRaisesRegex(ValueError, "candidate/split_256"):
            pairs.measure(libraries, True)

    def test_reads_cannot_change_input(self):
        libraries = {s: mock_records(Mock()) for s in pairs.SIDES}
        function = libraries["base"].newline_256
        correct = function.side_effect

        def corrupt(address, size):
            if size == 131:
                ctypes.memset(address, ord("Z"), 1)
            return correct(address, size)

        function.side_effect = corrupt
        with patch.object(scan, "BUFFERS", ((131, True),)), self.assertRaisesRegex(ValueError, "modified"):
            pairs.measure(libraries, True)

    def test_rejects_stale_compiler_revision_or_changed_kernel(self):
        with patch.object(pairs.subprocess, "check_output", return_value="abc\n"), \
                patch.object(pairs.subprocess, "run") as invoke:
            with self.assertRaisesRegex(ValueError, "revision"):
                pairs.build(Path("."), "other", Path("unused"), pairs.digest(scan.SOURCE))
            with self.assertRaisesRegex(ValueError, "before build"):
                pairs.build(Path("."), "abc", Path("unused"), "old")
            invoke.assert_not_called()
            with patch.object(pairs, "digest", side_effect=["old", "new"]), \
                    self.assertRaisesRegex(ValueError, "during build"):
                pairs.build(Path("."), "abc", Path("unused"), "old")

    def test_hosted_builds_share_candidate_source_and_capture_each_binary(self):
        def compiler(command, *, cwd, check, timeout):
            self.assertEqual(command[1:4], [cwd / "crank", "build", scan.SOURCE])
            self.assertEqual(tuple(command[4:-2]), pairs.FLAGS)
            command[-1].mkdir()
            (command[-1] / "module.so").write_bytes(command[-1].name.encode())

        def tool(command, *, cwd=None, **options):
            if command[0] == "clang":
                return "Clang version X"
            if command[1] == "show":
                return scan.SOURCE.read_bytes()
            return "cand" if cwd == scan.tasks.ROOT else "old"

        host = {"architecture": "x86_64", "cpu_model": "synthetic", "revision": "cand"}
        with tempfile.TemporaryDirectory() as work, patch.object(scan.tasks, "runner", return_value=host), \
                patch.object(scan.tasks, "hosted", return_value=True), patch.object(pairs.subprocess, "check_output", tool), \
                patch.object(pairs.subprocess, "run", side_effect=compiler) as invoke, \
                patch.object(pairs.ctypes, "CDLL", side_effect=lambda _: mock_records(Mock())), \
                patch.object(pairs, "capture") as capture, patch.object(scan, "BUFFERS", ((131, True),)):
            root = Path(work)
            # A base without the scan suite still receives the candidate source.
            base = root / "base-without-kernels"
            base.mkdir()
            self.assertFalse((base / scan.SOURCE.relative_to(scan.tasks.ROOT)).exists())
            pairs.main(["--base", str(base), "--base-sha", "old", "--output", work, "--summary", str(root / "md"), "--smoke"])
            report = json.loads((root / "pairs.json").read_text())
            self.assertIn("Smoke only", (root / "md").read_text())
            self.assertEqual(report["kernel_sha256"], pairs.digest(scan.SOURCE))
            self.assertEqual([call.kwargs["cwd"] for call in invoke.call_args_list], [base.resolve(), scan.tasks.ROOT])
            self.assertEqual(capture.call_count, 2)
            for side, call in zip(pairs.SIDES, capture.call_args_list, strict=True):
                build = report["builds"][side]
                self.assertEqual(build["module_bytes"], len(side))
                self.assertEqual(call.args[1:], (root / side, build["module_sha256"], scan.RECORD_EXPORTS))

            with patch.object(pairs.simd_scan_mixed, "measure", return_value={"cases": []}) as mixed:
                pairs.main(["--base", str(base), "--base-sha", "old", "--output", work,
                            "--summary", str(root / "md"), "--smoke", "--mixed"])
            self.assertIn("Mixed early stops", (root / "md").read_text())
            self.assertIn("mixed", json.loads((root / "pairs.json").read_text()))
            names = pairs.simd_scan_mixed.MIXED_EXPORTS
            self.assertEqual(mixed.call_args.args[1:], (True, pairs.paired_orders(names, 4)))
            for call in capture.call_args_list[-2:]:
                self.assertEqual(call.args[-1], scan.RECORD_EXPORTS + names)

    def test_workflow_and_host_gate(self):
        workflow = (scan.tasks.ROOT / ".github/workflows/simd-scan.yml").read_text()
        for item in ("crank_lang/backends/c/simd_mask.py", "crank_lang/backends/c/backend.py",
                     "tools.bench.simd_scan_pairs", "github.event.pull_request.base.sha", "simd-scan-code/matched",
                     "llvm-22 libclang-rt-22-dev", "llvm-objdump --version", "simd-mask-probe-"):
            self.assertIn(item, workflow)
        setup = workflow.index('echo /usr/lib/llvm-22/bin >> "$GITHUB_PATH"')
        self.assertLess(setup, workflow.index("python3 -m tools.bench.simd_scan "))
        self.assertLess(setup, workflow.index("python3 tools/checks/simd_native_probe/masks.py"))
        with patch.object(scan.tasks, "hosted", return_value=False), patch.object(pairs, "collect") as collect, \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            pairs.main(["--base", ".", "--base-sha", "old", "--output", ".", "--summary", "unused"])
        collect.assert_not_called()
