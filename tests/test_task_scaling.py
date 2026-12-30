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
        control = scaling.program(None)
        parallel = scaling.program(4)
        self.assertIn("let executor = task.sequential()", control)
        self.assertIn("let executor = task.parallel(host)", parallel)
        self.assertEqual(control.partition("fn main(")[0], parallel.partition("fn main(")[0])
        self.assertEqual(control.count("try spawn tasks"), 24)
        self.assertEqual(parallel.count("print(try shared(executor, ref jobs))"), 2)
        self.assertEqual(parallel.count("print(try shared_uneven(executor, ref jobs))"), 3)
        self.assertEqual(parallel.count("let jobs = try work.bounded_batch(65536, 4, 128)"), 1)
        self.assertEqual(parallel.count("print(work.bounded_grain(65536, 4, 128))"), 1)
        self.assertIn("work.bounded_batch(65536, 1, 128)", control)
        self.assertEqual(parallel.count("let jobs = try work.batch(65536, 64)"), 2)
        self.assertEqual(parallel.count("let jobs = try work.adaptive_batch(65536, 4)"), 2)
        self.assertIn(f"if index < {scaling.HEAVY_JOBS} {{ return {scaling.HEAVY_ROUNDS} }}", parallel)
        self.assertIn("mix((index as i64) + 1, uneven_rounds(index as i64))", parallel)
        self.assertIn("work.adaptive_batch(65536, 1)", control)
        self.assertIn("work.adaptive_batch(65536, 4)", parallel)
        self.assertIn("work.batch(65536, 64)", parallel)
        self.assertIn("mix((index as i64) + 1, 1)", parallel)
        self.assertNotIn("catch -1", parallel)
        self.assertIn("catch fail Error.Usage", parallel)
        self.assertIn("mix(base + offset + 1, rounds)", parallel)
        for i, (scopes, rounds, batch) in enumerate(scaling.CASES.values()):
            self.assertIn(f"'{i}' {{ print(try workload(executor, {scopes}, {rounds}, {batch})) }}", parallel)
        self.assertEqual(scaling.reference(1, 0), b"0\n")
        self.assertEqual(scaling.reference(1, 1),
                         f"{sum(x ^ (x >> 7) for x in range(48271, 9 * 48271, 48271))}\n".encode())

    def test_bounded_work_and_seed_equivalence(self):
        self.assertLessEqual(len(scaling.CASES), 10)
        rounds = sum(scopes * 8 * rounds * batch for scopes, rounds, batch in scaling.CASES.values())
        uneven = scaling.uneven_total(65536)
        self.assertEqual(uneven, 326_656)
        self.assertLess(rounds + len(scaling.SHARED) * 65536 + len(scaling.UNEVEN) * uneven, 40_000_000)
        selectors = [*map(str, range(len(scaling.CASES))), *scaling.SHARED.values(), *scaling.UNEVEN.values()]
        self.assertEqual(len(selectors), len(set(selectors)))
        with patch.object(scaling, "HEAVY_JOBS", 1), patch.object(scaling, "HEAVY_ROUNDS", 2):
            first = 48271
            second = first * 48271 % 2147483647
            light = 2 * 48271
            total = sum(x ^ (x >> 7) for x in (first, second)) % 1000000007 + (light ^ (light >> 7))
            self.assertEqual(scaling.uneven_reference(2), f"{total}\n".encode())
            self.assertEqual(scaling.uneven_total(2), 3)
        for case in ("tiny", "batched"):
            scopes, rounds, batch = scaling.CASES[case]
            self.assertEqual((scopes * 8 * batch, rounds), (65536, 1))
        self.assertGreater(scaling.CASES["batched"][2], 1)

    def test_crossover_requires_a_sustained_win_and_excludes_batches(self):
        def case(rounds, speeds, batch=1):
            return {"rounds_per_task": rounds, "jobs_per_task": batch, "jobs": 64,
                    "rounds_per_job": rounds // batch if batch else None, "verified_sum": 42,
                    "rows": [{"threads": n, "speedup_vs_one": speed, "median_ns": 10}
                             for n, speed in zip((2, 4, 8), speeds)]}
        cases = {"tiny": case(1, [2, 2, 2]), "middle": case(16, [1, 2, 2]),
                 "coarse": case(128, [2, 2, .5]), "batched": case(64, [.5, .5, .5], 64)}
        cases.update({name: case(64, [.5, .5, .5], 64) for name in scaling.SHARED})
        cases.update({name: case(64, [.5, .5, .5], None) | {"total_rounds": 96}
                      for name in scaling.UNEVEN})
        self.assertEqual(scaling.comparisons(cases)["crossover_rounds"], {"2": 128, "4": 1, "8": None})
        for field in ("jobs", "rounds_per_job", "verified_sum"):
            for name in ("batched", *scaling.SHARED):
                with self.subTest(field=field, name=name), patch.dict(cases[name], {field: 0}):
                    with self.assertRaisesRegex(ValueError, field):
                        scaling.comparisons(cases)
        for field in ("jobs", "total_rounds", "verified_sum"):
            for name in scaling.UNEVEN:
                with self.subTest(field=field, name=name), patch.dict(cases[name], {field: 0}):
                    with self.assertRaisesRegex(ValueError, f"uneven comparison differs in {field}"):
                        scaling.comparisons(cases)

    def test_mismatch_and_timeout_fail_closed(self):
        binaries = dict.fromkeys(scaling.THREADS, "fake")
        with patch.object(scaling, "invoke", side_effect=[b"42\n"] * 5 + [b"41\n"]):
            with self.assertRaisesRegex(ValueError, "expected"):
                scaling.measure(binaries, "0", b"42\n", 1, 0)
        with patch.object(scaling, "invoke", return_value=b"2\n42\n"):
            with self.assertRaisesRegex(ValueError, "expected"):
                scaling.measure(binaries, "a", b"42\n", 1, 0, dict.fromkeys(scaling.THREADS, 4))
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
            if len(command) > 2:
                if command[2] == "effects":
                    return json.dumps({"tasks": [{"function": "fan", "runs": "pool"}] * 6 +
                                                [{"function": "fan", "runs": "caller"}] * 2 +
                                                [{"function": "shared", "runs": "pool"}] * 8 +
                                                [{"function": "shared_uneven", "runs": "pool"}] * 7 +
                                                [{"function": "shared_uneven", "runs": "caller"}]})
                builds.append(command)
                return b""
            self.assertEqual(command[0].name, "program")
            key = command[0].parent.name.split("-")[1]
            selector = command[1]
            number = counts.get((selector, key), 0)
            counts[selector, key] = number + 1
            divisor = {"1": 2, "a": 2, "v": 2, "w": 4}.get(selector, 1)
            ticks[0] += durations[key] * (100, 1, 9, 2)[number] // divisor
            expected = scaling.uneven_reference(16) if selector in ("u", "v", "w") else scaling.reference(2, 1)
            if selector in ("f", "u"):
                return b"64\n" + expected
            if selector == "w":
                return {"control": b"3\n", "1": b"3\n", "2": b"2\n"}.get(key, b"1\n") + expected
            if selector in ("a", "v"):
                grain = {"control": 4, "1": 4, "2": 2, "4": 1, "8": 1}[key]
                return f"{grain}\n".encode() + expected
            return expected

        host = {"cpu_model": "synthetic", "logical_cpus": 8, "available_cpus": 4}
        with tempfile.TemporaryDirectory() as folder, patch.object(scaling, "hosted", return_value=True), \
                patch.object(scaling, "runner", return_value=host), patch.object(scaling, "CASES", {"tiny": (2, 1, 1), "batched": (1, 1, 2)}), \
                patch.object(scaling, "invoke", side_effect=invoke), patch.object(scaling, "MAX_GRAIN", 3), \
                patch.object(scaling.time, "perf_counter_ns", side_effect=lambda: ticks[0]):
            output, summary = Path(folder) / "report.json", Path(folder) / "summary.md"
            summary.write_text("before\n")
            scaling.main(["--output", str(output), "--summary", str(summary)])
            report = json.loads(output.read_text())
            case = report["cases"]["tiny"]
            self.assertEqual(report["batch_speedup"], {"sequential": 2, "1": 2, "2": 2, "4": 2, "8": 2})
            self.assertEqual(report["adaptive_speedup"], report["batch_speedup"])
            adaptive = report["cases"]["adaptive"]
            self.assertEqual(adaptive["verified_sum"], case["verified_sum"])
            self.assertEqual([row["grain"] for row in adaptive["rows"]], [4, 4, 2, 1, 1])
            self.assertEqual(adaptive["pool_eligible_sites"], 8)
            self.assertIn("| adaptive (grain 4)", summary.read_text())
            self.assertEqual(report["uneven_adaptive_speedup"], report["batch_speedup"])
            fixed, uneven, bounded = (report["cases"][name] for name in scaling.UNEVEN)
            self.assertEqual(report["uneven_bounded_speedup"], report["batch_speedup"])
            self.assertEqual([row["grain"] for row in bounded["rows"]], [3, 3, 2, 1, 1])
            self.assertEqual(bounded["verified_sum"], fixed["verified_sum"])
            self.assertEqual(bounded["pool_eligible_sites"], 7)
            self.assertIn("| uneven-bounded (grain 3)", summary.read_text())
            self.assertIn("adaptive grain versus a maximum of 3", summary.read_text())
            self.assertEqual(uneven["verified_sum"], fixed["verified_sum"])
            self.assertNotEqual(uneven["verified_sum"], case["verified_sum"])
            self.assertEqual((uneven["jobs"], uneven["total_rounds"]), (16, 4096))
            self.assertIsNone(uneven["rounds_per_job"])
            self.assertEqual([row["grain"] for row in fixed["rows"]], [64] * 5)
            self.assertEqual([row["grain"] for row in uneven["rows"]], [4, 4, 2, 1, 1])
            self.assertEqual(uneven["pool_eligible_sites"], 7)
            self.assertIn("| uneven-adaptive (grain 4)", summary.read_text())
            self.assertIn("### Uneven shared batch", summary.read_text())
            self.assertIn("same 16 jobs and 4,096 rounds", summary.read_text())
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
