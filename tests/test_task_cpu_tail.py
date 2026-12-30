"""Simulate task invocations with deterministic wall and child CPU clocks."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.bench import task_scaling as scaling


class TaskCostTests(unittest.TestCase):
    def test_child_cpu_includes_user_and_system_cost(self):
        usage = SimpleNamespace(ru_utime=0.25, ru_stime=0.125)
        resource = SimpleNamespace(RUSAGE_CHILDREN=-1, getrusage=lambda who: usage if who == -1 else None)
        with patch.dict("sys.modules", resource=resource), patch.object(scaling.sys, "platform", "linux"):
            self.assertEqual(scaling.child_cpu_ns(), 375000000)
        with patch.object(scaling.sys, "platform", "win32"):
            self.assertIsNone(scaling.child_cpu_ns())

    def simulate(self, times, cpu_times):
        counts = dict.fromkeys(scaling.THREADS, 0)
        order = []
        wall = cpu = 0

        def invoke(command, deadline, limit):
            nonlocal wall, cpu
            key, selector = command
            turn = counts[key]
            order.append(key)
            counts[key] += 1
            wall += times[turn] if turn else 999999
            cpu += cpu_times[turn] if turn else 444444
            return b"42\n"

        with patch.object(scaling, "invoke", side_effect=invoke), \
                patch.object(scaling.time, "perf_counter_ns", side_effect=lambda: wall), \
                patch.object(scaling, "child_cpu_ns", side_effect=lambda: cpu):
            rows = scaling.measure({n: n for n in scaling.THREADS}, "u", b"42\n", 1, 0,
                                   repeats=len(times))
        return rows, order[len(counts):]

    def test_long_rotation_and_nearest_rank_exclude_warmups(self):
        rows, order = self.simulate({i: i * 1000000 for i in range(1, 41)},
                                    {i: i * 2000000 for i in range(1, 41)})
        for n in scaling.THREADS:
            self.assertEqual(order[::5].count(n), 8)
        for row in rows:
            self.assertEqual(row["cpu_samples_ns"], [i * 2000000 for i in range(1, 41)])
            self.assertEqual(row["median_cpu_ns"], 41000000)
            self.assertEqual(row["p95_ns"], 38000000)
            self.assertEqual(row["cpu_per_wall"], 2)
        text = "\n".join(scaling.process_summary({"cases": {"spread-fixed": {"rows": rows}}, "repeats": 40}))
        self.assertIn("| spread-fixed | parallel 4 | 20.500 | 38.000 | 41.000 | 2.00 |", text)

    def test_cpu_uses_matched_samples_and_three_runs_have_no_p95(self):
        rows, _ = self.simulate({1: 1, 2: 2, 3: 4}, {1: 4, 2: 1, 3: 4})
        for row in rows:
            self.assertNotIn("p95_ns", row)
            self.assertEqual(row["cpu_per_wall"], 1)
        self.assertEqual(scaling.process_summary({"cases": {"old": {"rows": [{}]}}}), [])

    def test_manual_placement_workflow_records_all_samples(self):
        workflow = (scaling.ROOT / ".github/workflows/task-scaling.yml").read_text(encoding="utf-8")
        self.assertIn('if [[ "$PLACEMENT" == true ]]; then options+=(--placement --placement-repeats 40)', workflow)
        selectors = dict((selector, name) for name, selector in (scaling.UNEVEN | scaling.SPREAD).items())

        def invoke(command, deadline, limit):
            threads, selector = command
            name = selectors[selector]
            grain = scaling.expected_grain(name, 65536, threads)
            return f"{grain}\n{43 if name in scaling.SPREAD else 42}\n".encode()

        built = ({n: n for n in scaling.THREADS}, {"shared_uneven": 8, "shared_spread": 8})
        host = {"available_cpus": 4, "logical_cpus": 4, "cpu_model": "synthetic"}
        with tempfile.TemporaryDirectory() as folder, patch.object(scaling, "hosted", return_value=True), \
                patch.object(scaling, "runner", return_value=host), patch.object(scaling, "build", return_value=built), \
                patch.object(scaling, "uneven_reference", return_value=b"42\n"), \
                patch.object(scaling, "spread_reference", return_value=b"43\n"), \
                patch.object(scaling, "child_cpu_ns", side_effect=iter(range(5000))), \
                patch.object(scaling.time, "perf_counter_ns", side_effect=iter(range(5000))), \
                patch.object(scaling, "invoke", side_effect=invoke) as runs:
            report = Path(folder) / "report.json"
            summary = Path(folder) / "summary.md"
            flags = ["--output", str(report), "--summary", str(summary), "--placement-repeats", "40"]
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                scaling.main(flags)
            runs.assert_not_called()
            scaling.main([*flags, "--placement"])
            self.assertEqual(runs.call_count, 6 * 5 * 41)
            self.assertIn("P95 wall ms", summary.read_text(encoding="utf-8"))
            result = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(result["repeats"], 40)
            for case in result["cases"].values():
                for row in case["rows"]:
                    self.assertEqual(len(row["samples_ns"]), 40)
                    self.assertEqual(row["p95_ns"], 1)
                    self.assertEqual(row["cpu_samples_ns"], [1] * 40)
