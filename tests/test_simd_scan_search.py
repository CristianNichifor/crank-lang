"""Offline tests for hosted newline counting in the full search executable."""
import contextlib
from io import StringIO
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools.bench import simd_scan_search as trial


class SearchTrialTests(unittest.TestCase):
    def test_requires_hosted_runner_before_build(self):
        with patch.object(trial.timing.tasks, "hosted", return_value=False), \
                patch.object(trial.benchmark_rss, "prepare_collector") as collector, \
                contextlib.redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            trial.main(["--output", "ignored", "--summary", "ignored"])
        collector.assert_not_called()

    def test_rejects_mislabeled_gaps(self):
        for name, length in (("short", 64), ("dense", 31), ("dense_blocks", 62),
                             ("mixed", 0), ("sparse", 1), ("streaming", 0)):
            data = b"x" * length + (b"\n" if length else b"") + b"needle"
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "coverage"):
                trial.describe(name, data, *trial.inputs.oracle(data))

    def test_block_tail_rejects_mismatched_tails_even_with_identical_coverage(self):
        data, expected, coverage = trial.inputs.cases(smoke=True)["dense_blocks"]
        gaps = data.split(b"needle\n")
        gaps[1] = gaps[1][:-2] + b"\n"
        gaps[31] = b"x" + gaps[31]
        altered = b"needle\n".join(gaps)
        self.assertEqual(trial.inputs.oracle(altered), (expected, coverage))
        with self.assertRaisesRegex(ValueError, "coverage"):
            trial.describe("dense_blocks", altered, expected, coverage)

    def test_production_identity_is_checked_against_the_real_application(self):
        project = {file: trial.digest((trial.sources.APP / file).read_bytes())
                   for file in ("crank.toml", "main.crk", "options.crk", "matching/find.crk", "matching/wildcard.crk")}
        builds = {"simd256": {"sources": project}, "scalar": {"sources": {"matching/find.crk": "original"}}}
        trial.verify_production(builds)
        with patch.dict(project, {"matching/find.crk": "unmeasured"}), self.assertRaisesRegex(ValueError, "differs"):
            trial.verify_production(builds)
        with patch.dict(project, {"matching/scanner.crk": "trial"}), self.assertRaisesRegex(ValueError, "trial-only"):
            trial.verify_production(builds)
        builds["scalar"] = builds["simd256"]
        with self.assertRaisesRegex(ValueError, "frozen scalar"):
            trial.verify_production(builds)

    def test_no_match_is_status_one_with_empty_output(self):
        for status, stdout, stderr in ((1, b"", b""), (0, b"", b""), (1, b"wrong", b""), (1, b"", b"error")):
            result = SimpleNamespace(returncode=status, stdout=stdout, stderr=stderr, peak_rss_kib=0)

            def start(command, **kwargs):
                kwargs["stdout"].write(stdout)
                kwargs["stderr"].write(stderr)
                return contextlib.nullcontext(result)

            with patch.object(trial.app.subprocess, "Popen", side_effect=start), \
                    patch.object(trial.app, "wait_usage", return_value=SimpleNamespace(ru_utime=0, ru_stime=0)), \
                    patch.object(trial.benchmark_rss, "run_with_peak_rss", return_value=result) as collect:
                ok = status == 1 and not stdout and not stderr
                with contextlib.nullcontext() if ok else self.assertRaises(ValueError):
                    trial.app.run_program(["program", *trial.ARGS], b"", "empty", status=1)
                with contextlib.nullcontext() if ok else self.assertRaises(ValueError):
                    self.assertEqual(trial.peak("program", Path("empty"), b"", 1), 0)
                collect.assert_called_once_with(["program", "needle", "corpus.txt"], cwd=Path("empty"), timeout=60)

    def test_changed_input_invalidates_preflight(self):
        def mutate(command, expected, name, *, cwd, status):
            (cwd / "corpus.txt").write_bytes(b"changed")

        with tempfile.TemporaryDirectory() as work, patch.object(trial.app, "run_program", side_effect=mutate), \
                self.assertRaisesRegex(ValueError, "input changed"):
            trial.measure(dict.fromkeys(trial.sources.ARMS, "program"), Path(work), True)

    def test_paired_tail_is_distinct_from_ratio_of_tails(self):
        def row(samples):
            return {"wall_ns": trial.timing.stats(samples)}

        metrics = {"simd256": row([2, 8, 2, 8]), "logical64": row([8, 2, 8, 2])}
        result = trial.block_tail([list(metrics)] * 4, metrics)
        pair = result["vs_production"]["logical64"]
        self.assertEqual(pair["wins"], 2)
        self.assertEqual(pair["p95_over_production"], 1)
        self.assertEqual(pair["paired_ratio_p95"], 4)

    def test_full_protocol_with_synthetic_process_measurements(self):
        corpus = trial.inputs.cases(smoke=True)
        corpus["dense_blocks"] = trial.inputs.cases()["dense_blocks"]
        runs = []

        def build(command, **kwargs):
            folder = command[-1]
            self.assertEqual(kwargs["cwd"], folder.parent)
            self.assertEqual(tuple(command[4:-2]), trial.app.log.FLAGS)
            folder.mkdir()
            (folder / "program").write_bytes(folder.parent.name.encode())

        def execute(command, expected, name, *, cwd, status):
            arm = command[0].parent.parent.name
            self.assertEqual(command[1:], ["needle", "corpus.txt"])
            self.assertEqual(name, cwd.name)
            self.assertEqual(status, 1 if name in ("binary", "empty", "unmatched", "absent") else 0)
            self.assertEqual(expected, corpus[name][1])
            self.assertEqual((cwd / "corpus.txt").stat().st_size, len(corpus[name][0]))
            runs.append((name, arm))
            wall = {"scalar": 16, "grouped256": 2, "logical64": 4, "find32": 2}.get(arm, 8)
            # A faster median can still hide a worse tail.
            if name == "dense" and arm == "simd256" and runs.count((name, arm)) % 10 == 0:
                wall = 32
            return {"wall_ns": wall, "cpu_ns": 1}

        host = {"architecture": "mock", "cpu_model": "mock", "revision": "head"}
        with tempfile.TemporaryDirectory() as work, patch.object(trial.timing.tasks, "hosted", return_value=True), \
                patch.object(trial.timing, "runner", return_value=host), \
                patch.object(trial.inputs, "cases", return_value=corpus), \
                patch.object(trial.benchmark_rss, "prepare_collector", return_value={"method": "test"}), \
                patch.object(trial.app.subprocess, "run", side_effect=build), \
                patch.object(trial.app.subprocess, "check_output", return_value=b"assembly"), \
                patch.object(trial.app, "run_program", side_effect=execute), \
                patch.object(trial, "peak", return_value=42) as rss:
            folder = Path(work)
            trial.main(["--output", str(folder), "--summary", str(folder / "summary")])
            report = json.loads((folder / "search.json").read_text())
            self.assertIn("Arm/grouped", (folder / "summary").read_text())
            self.assertIn("Dense latency · 120 additional passes", (folder / "summary").read_text())
            self.assertIn("Dense 64-byte blocks · 120 passes", (folder / "summary").read_text())
        self.assertEqual(tuple(report["filters"]), trial.inputs.FILTER_TIMED)
        for name, case in report["filters"].items():
            cycles = 30 if name in ("dense", "dense_blocks") else 6
            self.assertEqual(case["orders"], trial.timing.orders(trial.FILTER_ARMS, cycles=cycles))
            if name != "dense":
                self.assertEqual(case["vs_production"]["find32"], dict(
                    paired_speedup=4, wins=cycles * 4, p95_over_production=0.25, paired_ratio_p95=0.25))
                self.assertEqual(case["vs_production"]["repeat256"]["paired_speedup"], 1)
        blocks = report["block_tail"]
        self.assertEqual(blocks["orders"], trial.timing.orders(trial.BLOCK_ARMS, cycles=30))
        self.assertEqual(blocks["vs_production"]["repeat256"]["paired_ratio_p95"], 1)
        self.assertEqual(blocks["vs_production"]["logical64"],
                         dict(paired_speedup=2, wins=120, p95_over_production=0.5, paired_ratio_p95=0.5))
        self.assertEqual(report["format"], "crank.simd-scan.search.v2")
        self.assertEqual((report["production"], report["baseline"]), ("simd256", "scalar"))
        tail = report["dense_tail"]
        self.assertEqual(len(tail["orders"]), 120)
        self.assertEqual(tail["vs_scalar"]["simd256"]["paired_speedup"], 2)
        self.assertEqual(tail["p95_over_scalar"]["simd256"], 2)
        self.assertEqual(tail["p95_over_scalar"]["control_a"], 1)
        self.assertEqual(tail["metrics"]["simd256"]["wall_ns"]["p95"], 32)
        self.assertIn("matching/find.crk", report["builds"]["scalar"]["sources"])
        self.assertIn("matching/scanner.crk", report["builds"]["logical64"]["sources"])
        self.assertEqual(len(report["orders"]), 24)
        self.assertEqual(rss.call_count, 3 * 12 * len(trial.inputs.TIMED))
        self.assertEqual(runs, [(name, arm) for name in corpus for arm in (*trial.sources.ARMS, *trial.sources.FILTERS)] +
                         [(name, "scalar" if arm.startswith("control") else arm)
                          for name in trial.inputs.TIMED for order in report["orders"] for arm in order] +
                         [("dense", "scalar" if arm == "control_a" else arm)
                          for order in tail["orders"] for arm in order] +
                         [("dense_blocks", "simd256" if arm == "repeat256" else arm)
                          for order in blocks["orders"] for arm in order] +
                         [(name, "simd256" if arm == "repeat256" else arm)
                          for name, case in report["filters"].items() for order in case["orders"] for arm in order])
        for name in trial.inputs.TIMED:
            case = report["cases"][name]
            self.assertEqual(case["control"]["paired_speedup"], 1)
            self.assertEqual(case["vs_scalar"]["logical64"], {"paired_speedup": 4, "wins": 24})
            self.assertEqual(case["logical64_vs"]["grouped256"], {"paired_speedup": 0.5, "wins": 0})
            self.assertEqual(case["grouped_vs"]["simd256"]["paired_speedup"], 4)
            self.assertEqual(case["direct_vs_mask"]["logical64"]["paired_speedup"], 2)
            self.assertEqual(case["metrics"]["logical64"]["peak_rss_kib"]["samples"], [42] * 3)
