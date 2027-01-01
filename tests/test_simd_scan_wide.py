"""Portable wide scan timing and workflow checks with synthetic native exports."""
import contextlib
import ctypes
import io
from itertools import count, permutations
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from tools.bench import simd_scan_wide as wide, simd_timing as timing


def newline(address, size):
    return ctypes.string_at(address, size).count(b"\n")


def library():
    lib = Mock()
    for name in wide.EXPORTS:
        getattr(lib, name).side_effect = newline
    return lib


class TimingTests(unittest.TestCase):
    def test_runner_identifies_workflow_attempt(self):
        with patch.dict(timing.os.environ, GITHUB_RUN_ID="42", GITHUB_RUN_ATTEMPT="3"), \
                patch.object(timing.tasks, "runner", return_value={"revision": "head"}), \
                patch.object(timing.Path, "read_text", return_value="flags : simd"), \
                patch.object(timing.subprocess, "check_output", return_value="clang\n"):
            self.assertEqual(timing.runner(), {"revision": "head", "run_id": "42", "attempt": "3",
                                               "cpu_features": ["simd"], "clang": "clang"})

    def test_positions_and_predecessors(self):
        for size in (4, 6, 8):
            labels = list(range(size))
            passes = timing.orders(labels, cycles=3)
            for column in zip(*passes, strict=True):
                self.assertCountEqual(column, 3 * labels)
            neighbours = [pair for order in passes for pair in zip(order, order[1:])]
            self.assertCountEqual(neighbours, 3 * list(permutations(labels, 2)))
        for labels in ([], [1, 2, 3], [1, 1]):
            with self.assertRaises(ValueError):
                timing.orders(labels)

    def test_nearest_rank_p95_and_ratios_preserve_pairs(self):
        values = list(range(24, 0, -1))
        self.assertEqual(timing.stats(values), {"median": 12.5, "p95": 23, "samples": values})
        self.assertEqual(timing.paired([20, 1, 12], [5, 2, 4]), {"paired_speedup": 3, "wins": 2})
        for invalid in ([1], [1, 0], [1, 2, 3]):
            with self.assertRaises(ValueError):
                timing.paired([1, 1], invalid)

    def test_feature_intersection(self):
        self.assertEqual(timing.cpu_features("flags : avx2 avx512f\nflags : avx2\n"), ["avx2"])
        self.assertEqual(timing.cpu_features("Features\t: fp asimd"), ["asimd", "fp"])
        self.assertEqual(timing.cpu_features("vendor : arm"), [])


class WideTests(unittest.TestCase):
    def test_orders_repeat_same_export_within_each_family(self):
        passes = wide.pass_orders()
        self.assertEqual(len(passes), 24)
        self.assertEqual(sum(p[0].startswith("count_") for p in passes), 12)
        for kind in wide.KINDS:
            group = [f"{kind}_{name}" for name in wide.ARMS + wide.CONTROLS]
            orders = [[name for name in p if name.startswith(kind + "_")] for p in passes]
            for column in zip(*orders, strict=True):
                self.assertCountEqual(column, 3 * group)

    def test_preflight_bad_high_lane_and_buffer_mutation(self):
        def ignore_last(address, size):
            return newline(address, size - 1 if size == 64 else size)

        def mutate(address, size):
            ctypes.memset(address - 1, 0, 1)
            return newline(address, size)

        for faulty in (ignore_last, mutate):
            with self.assertRaises(ValueError):
                wide.preflight({"mask_wide": faulty})

    def test_timed_wrong_result_rejected(self):
        functions = dict.fromkeys(wide.EXPORTS, newline)
        functions["count_wide"] = Mock(side_effect=[1, 0])
        data = ctypes.create_string_buffer(b"\n")
        with self.assertRaisesRegex(ValueError, "count_wide"):
            wide.compare(functions, ctypes.addressof(data), 1, 1, [["count_wide"]])

    def test_grouped_comparison_uses_same_pass_and_family(self):
        data = ctypes.create_string_buffer(b"\n")
        # 256 takes 8, grouped takes 6 or 3, and wide takes 2 in each family.
        with patch.object(wide.time, "perf_counter_ns",
                          side_effect=[0, 8, 8, 14, 14, 16, 16, 24, 24, 27, 27, 29]):
            rows = wide.compare(dict.fromkeys(wide.EXPORTS, newline), ctypes.addressof(data), 1, 1,
                                [["count_256", "count_2x256", "count_wide", "mask_256", "mask_2x256", "mask_wide"]])
        self.assertEqual(rows["count_wide"]["vs_grouped"]["paired_speedup"], 3)
        self.assertEqual(rows["mask_wide"]["vs_grouped"]["paired_speedup"], 1.5)

    def test_hosted_artifacts_and_controls(self):
        def build(command, deadline, limit):
            self.assertIn(wide.SOURCE, command)
            command[-1].mkdir()
            (command[-1] / "module.so").write_bytes(b"fixture")

        lib = library()
        host = {"architecture": "synthetic", "cpu_model": "synthetic"}
        with tempfile.TemporaryDirectory() as work, patch.object(wide.scan.tasks, "hosted", return_value=True), \
                patch.object(timing, "runner", return_value=host), patch.object(wide.scan.tasks, "invoke", side_effect=build), \
                patch.object(wide.ctypes, "CDLL", return_value=lib), patch.object(wide, "capture") as capture, \
                patch.object(wide, "BUFFERS", ((67, False),)), patch.object(wide.scan, "OFFSETS", (0, 63)), \
                patch.object(wide.time, "perf_counter_ns", side_effect=count(step=5)), \
                patch.object(wide.time, "process_time_ns", side_effect=count(step=7)):
            directory = Path(work)
            wide.main(["--output", work, "--summary", str(directory / "summary")])
            report = json.loads((directory / "wide.json").read_text(encoding="utf-8"))
            self.assertIn("Wide p95", (directory / "summary").read_text(encoding="utf-8"))
            self.assertEqual(capture.call_args.args[1:], (directory, report["module_sha256"], wide.EXPORTS))
            self.assertEqual(report["module_bytes"], 7)
            self.assertEqual([case["address_mod_64"] for case in report["cases"]], [0, 63])
            for case in report["cases"]:
                for label, row in case["rows"].items():
                    if "control" in label:
                        self.assertEqual(row["export"], label.split("_")[0] + "_256")
                    self.assertEqual(row["wall_ns"]["samples"], [5] * 24)
                    self.assertEqual(row["cpu_ns"]["samples"], [7] * 24)
                    self.assertEqual(row["vs_256"]["paired_speedup"], 1)
                self.assertEqual(case["rows"]["count_wide"]["vs_materialized"]["wins"], 0)
            self.assertEqual(lib.count_256.call_count - lib.count_wide.call_count, 2 * 24 * 2)

    def test_source_names_workflow_and_host_gate(self):
        source = wide.SOURCE.read_text(encoding="utf-8")
        for name in wide.EXPORTS:
            self.assertIn(f'export extern "C" fn {name}(data: []u8) -> u64', source)
        workflow = (wide.scan.tasks.ROOT / ".github/workflows/simd-scan.yml").read_text(encoding="utf-8")
        for path in ("tools/bench/simd_timing.py", "tools/bench/simd_scan_wide.py",
                     "tools/bench/simd_scan_app.py", "tools/bench/simd_scan_logs.py",
                     "benchmarks/simd-wide/main.crk", "benchmarks/simd-scan/service.crk"):
            self.assertIn("      - " + path, workflow)
        self.assertIn("arch: [x64, arm64]", workflow)
        self.assertIn("github.event_name == 'pull_request' || inputs.wide", workflow)
        for name in ("app", "wide"):
            self.assertIn(f"tools.bench.simd_scan_{name} --output simd-scan-code/{name}", workflow)
        for fixture in ("simd-wide/main", "simd-scan/service"):
            self.assertIn(f"./crank test benchmarks/{fixture}.crk --backend all", workflow)
        with patch.object(wide.scan.tasks, "hosted", return_value=False), patch.object(wide, "collect") as collect, \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            wide.main(["--output", "ignored", "--summary", "ignored"])
        collect.assert_not_called()
