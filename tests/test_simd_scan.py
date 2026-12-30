"""Offline checks for native scan measurement. No builds or native execution."""
from collections import Counter
import contextlib
import ctypes
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from tools.bench import simd_scan as scan


class NativeScanTests(unittest.TestCase):
    def test_python_oracle_and_native_exports(self):
        for count in range(136):
            self.assertEqual(scan.checksum(count), sum(33 * i % 67 for i in range(count)))
        self.assertEqual(scan.checksum(7), 291)
        self.assertEqual(scan.checksum(1_005_007), 15000 * 2211 + 291)
        source = scan.SOURCE.read_text(encoding="utf-8")
        for name in scan.EXPORTS:
            self.assertIn(f'export extern "C" fn {name}(rounds: u64) -> u64', source)

    def test_wrong_preflight_skips_all_timing(self):
        functions = dict.fromkeys(scan.EXPORTS, scan.checksum)
        functions["scan_128"] = lambda n: scan.checksum(n) + (n == 33)
        with patch.object(scan.time, "perf_counter_ns") as clock, self.assertRaisesRegex(ValueError, "scan_128"):
            scan.measure(functions, True)
        clock.assert_not_called()

    def test_wrong_timed_result_rejected(self):
        functions = dict.fromkeys(scan.EXPORTS, scan.checksum)
        calls = Counter()

        def incorrect(n):
            calls[n] += 1
            return scan.checksum(n) + (calls[n] > 1)

        functions["scan_4x128"] = incorrect
        with self.assertRaisesRegex(ValueError, "scan_4x128"):
            scan.measure(functions, True)
        self.assertEqual(calls[6707], 2)

    def test_pairs_divide_before_median_and_balance_neighbours(self):
        ticks = 0

        def function(durations):
            calls = 0

            def trial(n):
                nonlocal ticks, calls
                if n == 6707:
                    if calls:
                        ticks += durations[calls - 1]
                    calls += 1
                return scan.checksum(n)
            return trial

        functions = {name: function([5, 5, 5, 5]) for name in scan.EXPORTS}
        functions["scan_word"] = function([4, 8, 24, 32])
        functions["scan_256"] = function([1, 4, 12, 8])
        with patch.object(scan.time, "perf_counter_ns", side_effect=lambda: ticks):
            report = scan.measure(functions, True)
        self.assertEqual(report["rows"]["scan_256"]["paired_speedup"], 3)
        self.assertEqual(report["rows"]["scan_256"]["samples_ns"], [1, 4, 12, 8])
        self.assertEqual(report["rows"]["scan_256"]["faster_than_word"], 4)
        self.assertEqual(report["rows"]["scan_word"]["median_ns_per_scan"], 16 / 6707)
        for column in zip(*report["orders"], strict=True):
            self.assertCountEqual(column, scan.EXPORTS)
        neighbours = [pair for order in report["orders"] for pair in zip(order, order[1:])]
        self.assertCountEqual(neighbours, [(a, b) for a in scan.EXPORTS for b in scan.EXPORTS if a != b])

    def test_smoke_and_manual_workflow(self):
        workflow = (scan.tasks.ROOT / ".github/workflows/simd-scan.yml").read_text(encoding="utf-8")
        self.assertIn("workflow_dispatch:", workflow)
        self.assertIn("benchmarks/simd-scan/main.crk", workflow)
        self.assertIn('if [[ "$GITHUB_EVENT_NAME" == pull_request ]]; then options+=(--smoke)', workflow)
        self.assertIn("arch: [x64, arm64]", workflow)
        self.assertIn("ubuntu-24.04-arm", workflow)
        self.assertIn("python3 -m tools.bench.simd_scan", workflow)
        self.assertIn("path: simd-scan.json", workflow)

        def build(command, deadline, limit):
            self.assertEqual(command[:-1], [*scan.tasks.CRANK, "build", scan.SOURCE, "--target", "native",
                                            "--release", "--native-artifact", "shared", "-o"])
            command[-1].mkdir()
            (command[-1] / "module.so").write_bytes(b"fixture")

        for flags, repeats, rounds in ((["--smoke"], 4, 6707), ([], 12, 1_005_007)):
            library = Mock()
            for name in scan.EXPORTS:
                getattr(library, name).side_effect = scan.checksum
            host = {"architecture": "x86_64", "cpu_model": "synthetic"}
            with tempfile.TemporaryDirectory() as folder, patch.object(scan.tasks, "hosted", return_value=True), \
                    patch.object(scan.tasks, "runner", return_value=host), \
                    patch.object(scan.tasks, "invoke", side_effect=build) as compiler, \
                    patch.object(scan.ctypes, "CDLL", return_value=library) as load, \
                    patch.object(scan.time, "perf_counter_ns", side_effect=iter(range(100))):
                output, summary = Path(folder) / "report", Path(folder) / "summary"
                scan.main([*flags, "--output", str(output), "--summary", str(summary)])
                compiler.assert_called_once()
                self.assertEqual(Path(load.call_args.args[0]).name, "module.so")
                report = json.loads(output.read_text(encoding="utf-8"))
                self.assertEqual(report["module_bytes"], 7)
                self.assertEqual(len(report["orders"]), repeats)
                self.assertEqual(report["rounds"], rounds)
                self.assertEqual(report["verified_sum"], scan.checksum(rounds))
                self.assertEqual("PR smoke run" in summary.read_text(encoding="utf-8"), bool(flags))
                for name in scan.EXPORTS:
                    function = getattr(library, name)
                    self.assertEqual(function.argtypes, [ctypes.c_uint64])
                    self.assertIs(function.restype, ctypes.c_uint64)
                    self.assertEqual([call.args[0] for call in function.call_args_list],
                                     [*range(69), 134, rounds] + [rounds] * repeats)

    def test_refuse_non_hosted_before_build(self):
        with patch.object(scan.tasks, "hosted", return_value=False), patch.object(scan, "collect") as collect, \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            scan.main(["--output", "ignored", "--summary", "ignored"])
        collect.assert_not_called()
