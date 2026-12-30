"""Rehearse the manual grain comparison with deterministic clocks and no binaries."""
from collections import Counter
from contextlib import redirect_stderr
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.bench import task_scaling as scaling


class CapSweepTests(unittest.TestCase):
    def collect(self, bad=None):
        codes = {selector: case for case, selector in scaling.CAP_CASES.items()}
        totals = {"uniform": 101, "prefix": 102, "spread": 103}
        elapsed = 0
        self.calls = []
        seen = Counter()

        def invoke(command, deadline, limit):
            nonlocal elapsed
            threads, selector = command
            layout, cap = codes[selector]
            self.calls.append((layout, threads, cap))
            turn = seen[threads, selector]
            seen[threads, selector] += 1
            grain = cap or 65536 // (4 * (threads or 1))
            # First call is an outlier warmup. The paired median of the
            # remaining adaptive/capped ratios differs from a ratio of medians.
            times = (2, 4, 12, 16) if cap is None else (4, 2, 3, 32)
            elapsed += 1000000 * (times[turn % 4] if turn else 999)
            if bad == "grain" and turn == 0: grain += 1
            value = totals[layout] + (bad == "sum" and turn == 1)
            return f"{grain}\n{value}\n".encode()

        binaries = {n: n for n in scaling.THREADS}
        sites = dict.fromkeys(scaling.CAP_FUNCTIONS.values(), 8)
        host = {"cpu_model": "test", "available_cpus": 4, "logical_cpus": 4}
        with (patch.object(scaling, "runner", return_value=host),
              patch.object(scaling, "build", return_value=(binaries, sites)) as build,
              patch.object(scaling, "reference", return_value=b"101\n"),
              patch.object(scaling, "uneven_reference", return_value=b"102\n"),
              patch.object(scaling, "spread_reference", return_value=b"103\n"),
              patch.object(scaling, "child_cpu_ns", side_effect=lambda: elapsed),
              patch.object(scaling.time, "perf_counter_ns", side_effect=lambda: elapsed),
              patch.object(scaling, "invoke", side_effect=invoke)):
            report = scaling.collect_cap_sweep()
        build.assert_called_once()
        self.assertTrue(build.call_args.kwargs["cap_sweep"])
        return report

    def test_matched_totals_claims_and_samples(self):
        report = self.collect()
        self.assertEqual(json.loads(json.dumps(report)), report)
        self.assertEqual(len(self.calls), 2460)
        self.assertEqual(len(report["cases"]), 12)
        self.assertEqual(set(Counter(self.calls).values()), {41})
        for case in report["cases"].values():
            for row in case["rows"]:
                self.assertEqual(len(row["samples_ns"]), 40)
                self.assertEqual(row["cpu_per_wall"], 1)
                if case["maximum"] is not None:
                    self.assertEqual(row["grain"], case["maximum"])
                    self.assertEqual(row["paired_speedup_vs_adaptive"], 1.25)
                    self.assertEqual(row["p95_ns"], 32000000)
                    self.assertEqual(row["faster_than_adaptive"], 20)
        rows = {name: next(r for r in case["rows"] if r["threads"] == 4)
                for name, case in report["cases"].items()}
        self.assertEqual(rows["prefix-adaptive"]["largest_claim_rounds"], 265216)
        self.assertEqual(rows["prefix-cap-128"]["claims"], 512)
        self.assertEqual(rows["prefix-cap-128"]["largest_claim_share"], 32768 / 326656)
        self.assertEqual(rows["spread-cap-128"]["largest_claim_share"], 1 / 512)
        self.assertEqual(rows["uniform-cap-256"]["largest_claim_share"], 1 / 256)
        summary = scaling.cap_summary(report)
        self.assertIn("A worker can take several claims", summary)
        self.assertIn("prefix-cap-128 | parallel 4 | 128 | 512 | 10.03%", summary)
        self.assertIn("Median CPU ms", summary)

    def test_policy_win_can_be_slower_than_one_participant(self):
        report = self.collect()
        row = next(r for r in report["cases"]["prefix-cap-128"]["rows"] if r["threads"] == 4)
        row["speedup_vs_one"] = 0.83
        line = next(s for s in scaling.cap_summary(report).splitlines()
                    if s.startswith("| prefix-cap-128 | parallel 4 |"))
        self.assertTrue(line.endswith("| 1.25× | 20 | 0.83× |"), line)

    def test_each_policy_and_executor_leads_equally_often(self):
        self.collect()
        for placement in scaling.CAP_FUNCTIONS:
            timed = [call for call in self.calls if call[0] == placement][20:]
            self.assertEqual(Counter((n, cap) for _, n, cap in timed[::20]),
                             Counter({(n, cap): 2 for n in scaling.THREADS for cap in scaling.CAPS}))

    def test_verifies_grain_even_in_warmup_and_sum_during_timing(self):
        for bad in ("grain", "sum"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "expected"):
                self.collect(bad)

    def test_conflicting_checksums_stop_before_building(self):
        with (patch.object(scaling, "reference", return_value=b"99\n"),
              patch.object(scaling, "uneven_reference", return_value=b"102\n"),
              patch.object(scaling, "spread_reference", return_value=b"102\n"),
              patch.object(scaling, "build") as build):
            with self.assertRaisesRegex(ValueError, "distinct checksums"):
                scaling.collect_cap_sweep()
            build.assert_not_called()

    def test_manual_mode_is_exclusive_and_keeps_host_guard(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(scaling, "collect_cap_sweep") as collect:
            output, summary = Path(folder) / "out.json", Path(folder) / "out.md"
            args = ["--cap-sweep", "--output", str(output), "--summary", str(summary)]
            with redirect_stderr(io.StringIO()):
                with patch.object(scaling, "hosted", return_value=False), self.assertRaises(SystemExit):
                    scaling.main(args)
                with patch.object(scaling, "hosted", return_value=True):
                    for flags in (["--placement"], ["--placement-repeats", "40"]):
                        with self.assertRaises(SystemExit): scaling.main(args + flags)
            collect.assert_not_called()
            with patch.object(scaling, "hosted", return_value=True), patch.object(scaling, "cap_summary", return_value="OK"):
                collect.return_value = {"cases": {}}
                scaling.main(args)
                self.assertEqual(json.loads(output.read_text()), {"cases": {}})
                self.assertEqual(summary.read_text(), "OK")
        workflow = (scaling.ROOT / ".github/workflows/task-scaling.yml").read_text()
        self.assertIn("CAP_SWEEP: ${{ inputs.cap_sweep }}", workflow)
        self.assertIn('if [[ "$CAP_SWEEP" == true ]]; then options+=(--cap-sweep)', workflow)
