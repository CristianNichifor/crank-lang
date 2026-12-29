"""Offline checks for hosted measurements. Never build or run a benchmark here."""
from contextlib import redirect_stderr
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools.bench import task_scaling as scaling


class TaskScalingTests(unittest.TestCase):
    def test_requires_hosted_linux_before_collecting(self):
        with patch.object(sys, "platform", "linux"), patch.dict(os.environ, {}, clear=True), \
                patch.object(scaling, "collect") as collect, redirect_stderr(StringIO()):
            with self.assertRaises(SystemExit):
                scaling.main(["--output", "ignored", "--summary", "ignored"])
            collect.assert_not_called()
            os.environ.update(GITHUB_ACTIONS="true", RUNNER_OS="Linux", CRANK_TASK_RUNNER="github-hosted")
            self.assertTrue(scaling.hosted())
            os.environ["RUNNER_ENVIRONMENT"] = "self-hosted"
            self.assertFalse(scaling.hosted())

    def test_cpu_model_and_arm_part(self):
        self.assertEqual(scaling.cpu_model("model name : test CPU"), "test CPU")
        self.assertEqual(scaling.cpu_model("CPU implementer : 0x41\nCPU part : 0xd49"),
                         "CPU implementer 0x41 CPU part 0xd49")

    def test_control_and_parallel_share_kernel(self):
        control = scaling.program(5, 23, False)
        parallel = scaling.program(5, 23, True)
        self.assertIn("try workload(task.sequential(), 5, 23)", control)
        self.assertIn("try workload(task.parallel(host), 5, 23)", parallel)
        self.assertEqual(control.partition("fn main(")[0], parallel.partition("fn main(")[0])
        self.assertEqual(control.count("try spawn tasks"), 8)
        self.assertNotIn("catch", parallel)
        self.assertEqual(scaling.reference(1, 0), b"0\n")
        self.assertEqual(scaling.reference(1, 1),
                         f"{sum(x ^ (x >> 7) for x in range(48271, 9 * 48271, 48271))}\n".encode())

    def test_mismatch_and_timeout_fail_closed(self):
        binaries = dict.fromkeys(scaling.THREADS, "fake")
        with patch.object(scaling, "invoke", side_effect=[b"42\n"] * 5 + [b"41\n"]):
            with self.assertRaisesRegex(ValueError, "expected"):
                scaling.measure(binaries, b"42\n", 1, 0)
        with patch.object(subprocess, "run") as run:
            with self.assertRaises(TimeoutError):
                scaling.invoke(["fake"], -1, 1)
            run.assert_not_called()

    def test_build_matrix_summary_and_samples(self):
        builds = []
        ticks = [0]
        counts = {}
        durations = {"control": 20, "1": 24, "2": 16, "4": 8, "8": 6}

        def invoke(command, deadline, limit):
            if len(command) > 1:
                if command[2] == "effects":
                    return json.dumps({"tasks": [{"runs": "pool"}] * 6 + [{"runs": "caller"}] * 2})
                builds.append(command)
                return b""
            self.assertEqual(command[0].name, "program")
            key = command[0].parent.name.split("-")[1]
            number = counts.get(key, 0)
            counts[key] = number + 1
            ticks[0] += durations[key] * (100, 1, 9, 2)[number]
            return b"0\n"

        host = {"cpu_model": "synthetic", "logical_cpus": 8, "available_cpus": 4}
        with tempfile.TemporaryDirectory() as folder, patch.object(scaling, "hosted", return_value=True), \
                patch.object(scaling, "runner", return_value=host), patch.object(scaling, "CASES", {"tiny": (2, 0)}), \
                patch.object(scaling, "invoke", side_effect=invoke), \
                patch.object(scaling.time, "perf_counter_ns", side_effect=lambda: ticks[0]):
            output, summary = Path(folder) / "report.json", Path(folder) / "summary.md"
            summary.write_text("before\n")
            scaling.main(["--output", str(output), "--summary", str(summary)])
            case = json.loads(output.read_text())["cases"]["tiny"]
            self.assertTrue(summary.read_text().startswith("before\n## Native task scaling"))
            self.assertIn("6/8", summary.read_text())
            self.assertIn("75.0%", summary.read_text())
        self.assertEqual(len(builds), 5)
        self.assertNotIn("--threads", builds[0])
        self.assertEqual([cmd[cmd.index("--threads") + 1] for cmd in builds[1:]], ["1", "2", "4", "8"])
        self.assertTrue(all("--release" in cmd and "native" in cmd for cmd in builds))
        self.assertIsNone(case["rows"][0]["efficiency"])
        self.assertEqual(case["rows"][1]["speedup_vs_one"], 1)
        four = case["rows"][3]
        self.assertEqual(four["samples_ns"], [8, 72, 16])
        self.assertEqual(four["median_ns"], 16)
        self.assertEqual(four["ns_per_scope"], 8)
        self.assertEqual(four["speedup_vs_one"], 3)
        self.assertEqual(four["efficiency"], .75)
