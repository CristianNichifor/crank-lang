"""Offline checks for whole-program scan comparisons. No compiler or CLI runs."""
import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tools.bench import simd_scan_log as trial


class LogTrialTests(unittest.TestCase):
    def test_isolated_projects_change_only_the_scanner(self):
        with tempfile.TemporaryDirectory() as work:
            sources = trial.prepare(Path(work))
            for source in sources.values():
                self.assertEqual(source.read_bytes(), (trial.APP / "main.crk").read_bytes())
            entry = (trial.APP / "entry.crk").read_bytes()
            self.assertEqual(sources["word"].with_name("entry.crk").read_bytes(), entry)
            candidate = sources["simd128"].with_name("entry.crk").read_text()
            self.assertNotIn("bytes.visible_ascii_end", candidate)
            self.assertIn("visible_end(16, line, from) catch fail Error.BadService", candidate)
            self.assertIn("if at == from or at - from > NAME_LIMIT", candidate)
            self.assertIn("try simd_slice.load(u8, N, data, at)", candidate)
            self.assertEqual(candidate.split("pub fn parse_line(")[1], (trial.APP / "entry.crk").read_text().split("pub fn parse_line(")[1])
            with self.assertRaises(ValueError):
                trial.vector_entry(candidate, trial.scan.SOURCE.read_text())
            with self.assertRaises(ValueError):
                trial.vector_entry(entry.decode(), "")

    def test_boundary_inputs_use_independent_oracle(self):
        case = trial.boundary_case()
        self.assertEqual(case.data.count(b"\n"), 20000)
        self.assertIn(b"a" * 64 + b" ", case.data)
        self.assertIn(b"a" * 65 + b"\t", case.data)
        self.assertIn(b"b" * 15 + b"\x80", case.data)
        self.assertIn(b"a" * 64, case.stdout)
        self.assertNotIn(b"a" * 65, case.stdout)
        self.assertIn(b"service is not 1 to 64", case.stdout)

    def test_host_gate_and_workflow(self):
        with patch.object(trial.scan.tasks, "hosted", return_value=False), patch.object(trial, "build") as build, \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            trial.main(["--output", "unused", "--summary", "unused"])
        build.assert_not_called()
        workflow = (trial.scan.tasks.ROOT / ".github/workflows/simd-scan.yml").read_text()
        self.assertIn("github.event_name == 'pull_request' || inputs.log_summary", workflow)
        self.assertIn('python3 -m tools.bench.simd_scan_log "', workflow)
        self.assertIn("--output simd-scan-code/log-summary.json", workflow)

    def test_outcome_failures_rejected_after_preflight(self):
        case = trial.programs.log_case("small", b"")
        for code, stdout, stderr in ((1, case.stdout, b""), (0, b"", b""), (0, case.stdout, b"warning")):
            good = subprocess.CompletedProcess([], 0, case.stdout, b"")
            bad = subprocess.CompletedProcess([], code, stdout, stderr)
            with self.subTest(code=code, stderr=stderr), tempfile.TemporaryDirectory() as work, \
                    patch.object(trial.programs, "log_summary", return_value=[case]), \
                    patch.object(trial, "boundary_case", return_value=trial.programs.log_case("boundaries", b"")), \
                    patch.object(trial.subprocess, "run", side_effect=[good] * 5 + [bad]) as run, \
                    self.assertRaisesRegex(ValueError, "small"):
                trial.measure({"word": "w", "simd128": "s"}, Path(work), True)
            self.assertEqual(run.call_count, 6)

    def test_paired_statistics(self):
        result = trial.compare({"a": [8, 24, 6, 3], "b": [4, 6, 2, 4]}, "a", "b")
        self.assertEqual(result["paired_speedup"], 2.5)
        self.assertEqual(result["second_wins"], 3)

    def test_hosted_protocol_balances_positions_and_uses_same_word_binary(self):
        cases = [trial.programs.log_case(name, name.encode()) for name in (*trial.programs.SIZES, "empty")]
        extra = trial.programs.log_case("boundaries", b"\n")
        expected = {case.data: case.stdout for case in [*cases, extra]}
        runs = []

        def invoke(command, **kwargs):
            if len(command) > 1:
                output = command[-1]
                self.assertEqual(command[2], "build")
                self.assertEqual(tuple(command[4:-2]), trial.FLAGS)
                self.assertEqual(kwargs["cwd"], output.parent)
                output.mkdir()
                (output / "program").write_bytes(output.parent.name.encode())
                return
            data = kwargs["stdin"].read()
            runs.append((command[0], data))
            return subprocess.CompletedProcess(command, 0, expected[data], b"")

        host = {"architecture": "mock", "cpu_model": "mock", "revision": "head"}
        for smoke, repeats in ((True, 4), (False, 12)):
            runs.clear()
            with tempfile.TemporaryDirectory() as work, patch.object(trial.scan.tasks, "hosted", return_value=True), \
                    patch.object(trial.scan.tasks, "runner", return_value=host), \
                    patch.object(trial.programs, "log_summary", return_value=cases), \
                    patch.object(trial, "boundary_case", return_value=extra), \
                    patch.object(trial.time, "perf_counter_ns", side_effect=iter(range(1000))), \
                    patch.object(trial.subprocess, "check_output", return_value="Clang"), \
                    patch.object(trial.subprocess, "run", side_effect=invoke):
                output, summary = Path(work) / "json", Path(work) / "md"
                trial.main(["--output", str(output), "--summary", str(summary)] + (["--smoke"] if smoke else []))
                report = json.loads(output.read_text())
                self.assertEqual("Smoke only" in summary.read_text(), smoke)
            self.assertEqual(len(report["inputs"]), 5)
            self.assertEqual(len(report["cases"]), 4)
            self.assertEqual(len(report["orders"]), repeats)
            self.assertEqual(len(runs), 10 + 16 * repeats)
            self.assertEqual(report["cases"]["large"]["samples_ns"]["simd128"], [1] * repeats)
            for position in zip(*report["orders"]):
                for arm in trial.PASSES[0]:
                    self.assertEqual(position.count(arm), repeats // 4)
            word, simd = runs[0][0], runs[1][0]
            self.assertNotEqual(word, simd)
            self.assertEqual(runs[10:], [(simd if arm == "simd128" else word, case.data)
                                         for case in [*cases[:3], extra] for order in report["orders"] for arm in order])
