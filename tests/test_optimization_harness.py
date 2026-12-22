"""Controlled comparisons reuse the corpus and keep verification untimed."""
from pathlib import Path
import io
import json
import random
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from tools.bench import benchmark_config_arena as arena
from tools.bench import benchmark_optimizations as bench


class OptimizationHarnessTests(unittest.TestCase):
    def test_commands_pair_native_modes_on_one_candidate_and_archive_direct(self):
        dest = Path("/tmp/optimization-harness-test")
        commands = bench.build_commands(dest)
        self.assertEqual(tuple(commands), bench.VARIANTS)
        for mode in bench.MODES:
            command = commands["native-" + mode]
            self.assertEqual(command[command.index("--native-lto") + 1], mode)
            self.assertIn("--release", command)
            self.assertIn(str(dest / "snapshots/candidate/crank"), command)
        for name in ("baseline", "candidate"):
            command = commands["direct-" + name]
            self.assertIn(str(dest / "snapshots" / name / "crank"), command)
            self.assertIn("--wasm-backend", command)
            self.assertNotIn("--native-lto", command)

    def test_experimental_fusion_only_changes_direct_candidate_command(self):
        default = bench.build_commands(Path("/tmp/paired"))
        enabled = bench.build_commands(Path("/tmp/paired"), candidate_fuse_try_push=True)
        for variant in bench.VARIANTS:
            if variant == "direct-candidate":
                self.assertEqual(enabled[variant], default[variant] + ["--wasm-fuse-try-push"])
            else:
                self.assertEqual(enabled[variant], default[variant])

    def test_complete_preflight_checks_every_distinct_artifact_and_all_warmups_without_clocks(self):
        with patch.object(arena, "verify_case") as verify, \
             patch.object(arena, "execute", side_effect=AssertionError("timed execute")), \
             patch.object(bench.time, "perf_counter_ns", side_effect=AssertionError("clock")):
            counts = bench.preflight(Path("/unused"), {})
        self.assertEqual(set(counts), set(bench.VARIANTS))
        self.assertEqual(len(arena.verification_cases()), 223)
        self.assertEqual(verify.call_count, 223 * 5 + 6)
        for variant in bench.VARIANTS:
            self.assertEqual(counts[variant]["oracle_cases"], 223)
            self.assertEqual(counts[variant]["checked_warmup_calls"], 12 if variant.startswith("direct-") else 0)
        self.assertEqual(sum(call.args[-1] == 3 for call in verify.call_args_list if len(call.args) == 6), 6)

    def test_seeded_rounds_keep_input_mode_pairs_adjacent_and_metrics_separate(self):
        first = bench.jobs(random.Random(bench.SEED))
        self.assertEqual(first, bench.jobs(random.Random(bench.SEED)))
        self.assertEqual(len(first), 21)
        for size in arena.workloads():
            for mode in ("process", "first", "fourth"):
                indexes = [index for index, row in enumerate(first) if row[:2] == (size, mode)]
                self.assertEqual(indexes, list(range(min(indexes), max(indexes) + 1)))
                expected = set(bench.VARIANTS[:3] if mode == "process" else bench.VARIANTS[3:])
                self.assertEqual({first[index][2] for index in indexes}, expected)

    def test_drift_guard_rejects_source_or_artifact_changes(self):
        state = {"head": "commit", "dirty": "", "sources": {}}
        with patch.object(bench, "state", return_value={**state, "dirty": "modified"}):
            with self.assertRaisesRegex(AssertionError, "drift"):
                bench.assert_unchanged(Path("/unused"), state, {}, {}, {}, {})
        with patch.object(bench, "state", return_value=state), \
             patch.object(bench, "inventory", return_value={"changed": {}}):
            with self.assertRaisesRegex(AssertionError, "drift"):
                bench.assert_unchanged(Path("/unused"), state, {}, {}, {}, {})

    def test_measure_requires_clean_snapshot_before_build_or_timing(self):
        with patch.object(bench, "state", return_value={"dirty": "modified"}), \
             patch.object(bench, "discover_tools", side_effect=AssertionError("tool access")), \
             patch.object(bench.time, "perf_counter_ns", side_effect=AssertionError("clock")):
            with self.assertRaises(SystemExit):
                bench.main(["measure", "--output-dir", "/unused"])

    def test_measure_rejects_changed_baseline_before_build(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / "verification.json").write_text(json.dumps({
                "snapshots": {"baseline": {"commit": "a" * 40}}}))
            with patch.object(bench, "state", return_value={"dirty": ""}), \
                 patch.object(bench, "discover_tools", return_value={}), \
                 patch.object(bench, "tool_pins", return_value={}), \
                 patch.object(bench, "git", return_value="b" * 40), \
                 patch.object(bench, "build_commands", side_effect=AssertionError("build")):
                with self.assertRaises(SystemExit):
                    bench.main(["measure", "--output-dir", str(directory), "--baseline", "other"])

    def test_rss_checks_each_exact_variant_on_large_input_without_timing(self):
        wire, expected = arena.workloads()["large"]
        dest = Path("/unused")
        with patch.object(arena, "collect_peak_rss", side_effect=range(5)) as collect, \
             patch.object(bench.time, "perf_counter_ns", side_effect=AssertionError("clock")):
            records = bench.rss_observations(dest, {})
        self.assertEqual(records, dict(zip(bench.VARIANTS, range(5))))
        for variant, call in zip(bench.VARIANTS, collect.call_args_list):
            parent, engine = bench.layout(dest, variant)
            self.assertEqual(call.args, (parent, engine, {}, wire, expected))
        with patch.object(arena, "collect_peak_rss", side_effect=RuntimeError("RSS missing")):
            with self.assertRaisesRegex(RuntimeError, "RSS missing"):
                bench.rss_observations(dest, {})

    def test_current_source_pins_include_reused_hosts_corpus_and_collector(self):
        sources = bench.current_sources()
        for name in ("tools/bench/benchmark_optimizations.py", "tools/bench/benchmark_config_arena.py", "tools/bench/benchmark_config_hashed.py",
                     "tools/bench/benchmark_programs_wasm.mjs", "runtime/js/wasm-runtime.mjs", "benchmarks/config-arena/verify_wasm.mjs",
                     "tests/test_config_program.py", "crank_lang/tooling/benchmark_rss.py", "crank_lang/tooling/benchmark_rss.c",
                     "tests/test_optimization_harness.py", "docs/reports/optimization-benchmark.md"):
            self.assertEqual(sources[name], arena.sha((bench.ROOT / name).read_bytes()))

    def test_paired_statistics_use_matching_rounds_instead_of_independent_medians(self):
        samples = [{"round": round_id, "variant": "baseline", "ms": value}
                   for round_id, value in enumerate((1, 100, 10))]
        samples += [{"round": round_id, "variant": "candidate", "ms": value}
                    for round_id, value in reversed(list(enumerate((2, 110, 30))))]
        result = bench.paired_summary(samples, "baseline", "candidate")
        self.assertEqual(result["pairs"], 3)
        self.assertEqual(result["delta_ms"], {"median": 10, "min": 1, "max": 20})
        self.assertEqual(result["ratio"], {"median": 2, "min": 1.1, "max": 3})
        for invalid in (samples[:-1], samples + [samples[0]]):
            with self.assertRaises(AssertionError):
                bench.paired_summary(invalid, "baseline", "candidate")
        samples[0]["ms"] = 0
        result = bench.paired_summary(samples, "baseline", "candidate")
        self.assertIsNone(result["ratio"])
        self.assertEqual(result["zero_baselines"], 1)

    def test_report_ranges_and_native_direct_pair_modes_are_explicit(self):
        report = {"artifacts": dict.fromkeys(bench.VARIANTS, {"bytes": 1}),
                  "workloads": {"small": {}}, "rss_kib": dict.fromkeys(bench.VARIANTS, 10),
                  "build_samples": [], "samples": []}
        for round_id in range(3):
            for index, variant in enumerate(bench.VARIANTS, 1):
                report["build_samples"].append({"round": round_id, "variant": variant,
                                                "ms": index + round_id})
                modes = ("process",) if variant.startswith("native-") else ("first", "fourth")
                for mode in modes:
                    report["samples"].append({"round": round_id, "variant": variant, "input": "small",
                                               "mode": mode, "metrics": {"process_ms": index + round_id,
                                                                             "guest_ms": index + round_id + 10}})
        report["paired_summaries"] = bench.comparison_summaries(report)
        self.assertEqual(len(report["paired_summaries"]), 7)
        self.assertEqual({row["metric"] for row in report["paired_summaries"]},
                         {"build_ms", "process_ms", "guest_ms"})
        rendered = bench.render(report)
        self.assertIn("median [min–max]", rendered)
        self.assertIn("2.000 [1.000–3.000]", rendered)
        self.assertIn("native-thin / native-none", rendered)
        self.assertIn("native-full / native-none", rendered)
        self.assertIn("direct-candidate / direct-baseline", rendered)
        self.assertIn("1.000 [1.000–1.000]", rendered)
        self.assertIn("not confidence intervals", rendered)

    def test_baseline_archive_records_full_commit_and_rejects_workload_changes(self):
        for changed in (None, "core/library.crk", "examples/config-arena-report.crk"):
            with self.subTest(changed=changed), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary) / "source"
                dest = Path(temporary) / "results"
                dest.mkdir()
                contents = {"core/library.crk": b"module library\n",
                            "examples/config-arena-report.crk": b"fn main(){}\n"}
                for name, content in contents.items():
                    path = root / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(content)
                before = {"head": "b" * 40, "dirty": "", "sources": {name: arena.sha(content)
                                                                             for name, content in contents.items()}}
                def archive(command):
                    self.assertEqual(command[:3], ["git", "archive", "--format=tar"])
                    self.assertEqual(command[-1], "a" * 40)
                    with tarfile.open(command[command.index("--output") + 1], "w") as stream:
                        for name, content in contents.items():
                            if name == changed: content += b"changed"
                            info = tarfile.TarInfo(name)
                            info.size = len(content)
                            stream.addfile(info, io.BytesIO(content))
                with patch.object(bench, "ROOT", root), patch.object(bench, "git", return_value="a" * 40), \
                     patch.object(bench, "state", return_value=before), patch.object(arena, "command", side_effect=archive):
                    if changed:
                        with self.assertRaisesRegex(AssertionError, "workload differs"):
                            bench.prepare_snapshots(dest, before)
                    else:
                        record = bench.prepare_snapshots(dest, before)
                        self.assertEqual(record["baseline"]["commit"], "a" * 40)
                        self.assertEqual(len(record["baseline"]["archive_sha256"]), 64)
                        self.assertEqual(record["baseline"]["sources"], record["candidate"]["sources"])
                        self.assertEqual(record["candidate"]["sources"], before["sources"])
                        self.assertEqual(record["unchanged_workload"], sorted(contents))


if __name__ == "__main__":
    unittest.main()
