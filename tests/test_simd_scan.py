"""Offline checks for native scan measurement. No builds or native execution."""
from collections import Counter
import contextlib
import ctypes
import io
from itertools import count
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from tools.bench import simd_scan as scan


def mock_records(library):
    def newline(address, size):
        return len(ctypes.string_at(address, size).split(b"\n")) - 1

    def split(address, size):
        parts = ctypes.string_at(address, size).split(b",")
        offset = total = 0
        for part in parts[:-1]:
            offset += len(part) + 1
            total += offset
        return total

    for name in scan.NEWLINE_EXPORTS:
        getattr(library, name).side_effect = newline
    for name in scan.SPLIT_EXPORTS:
        getattr(library, name).side_effect = split
    return library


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
            library = mock_records(Mock())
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
                self.assertEqual("record_preflight_cases" in report, bool(flags))
                if flags:
                    self.assertGreater(report["record_preflight_cases"], 750)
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

    def test_long_runs_check_addresses_sizes_and_raw_pairs(self):
        library = Mock()

        def scan_bytes(address, size):
            data = ctypes.string_at(address, size)
            return next((i for i, value in enumerate(data) if not 33 <= value <= 126), size)

        for name in scan.LONG_EXPORTS:
            getattr(library, name).side_effect = scan_bytes
            self.assertIn(f'export extern "C" fn {name}(data: []u8) -> usize', scan.SOURCE.read_text(encoding="utf-8"))
        self.assertEqual(scan.BUFFERS, ((65536, False), (4194304, False), (4194307, True)))
        with patch.object(scan, "BUFFERS", ((128, False), (131, True))), \
                patch.object(scan.time, "perf_counter_ns", side_effect=iter(range(1000))):
            report = scan.measure_long(library)
        self.assertEqual(len(report["orders"]), 12)
        self.assertEqual(report["format"], "crank.simd-scan.long.v1")
        self.assertEqual([(case["address_mod_64"], case["verified_prefix"]) for case in report["cases"]],
                         [(offset, length) for length in (128, 130) for offset in (0, 1, 15, 31, 63)])
        for name in scan.LONG_EXPORTS:
            function = getattr(library, name)
            self.assertEqual(function.argtypes, [ctypes.c_void_p, ctypes.c_size_t])
            self.assertIs(function.restype, ctypes.c_size_t)
            self.assertEqual(function.call_args_list, library.long_word.call_args_list)
            for case in report["cases"]:
                row = case["rows"][name]
                self.assertEqual(row["samples_ns"], [1] * 12)
                self.assertEqual(row["paired_speedup"], 1)
                self.assertEqual(row["median_gib_per_s"], case["bytes"] * 1e9 / 2**30)
        report["runner"] = {"architecture": "synthetic", "cpu_model": "synthetic"}
        self.assertIn("| 131 | 63 | stop | `long_256`", scan.long_summary(report))

    def test_long_rejects_wrong_stop_and_wrong_timed_result(self):
        data = (ctypes.c_ubyte * 128)()
        functions = dict.fromkeys(scan.LONG_EXPORTS, lambda address, size: size)
        orders = [scan.pass_order(scan.LONG_EXPORTS, 0)]
        with patch.object(scan.time, "perf_counter_ns") as clock, self.assertRaisesRegex(ValueError, "expected 63"):
            scan.long_case(functions, data, False, orders)
        clock.assert_not_called()
        functions = {name: Mock(side_effect=[63, 127, 128]) for name in scan.LONG_EXPORTS}
        with self.assertRaisesRegex(ValueError, "expected 127"):
            scan.long_case(functions, data, True, orders)

    def test_long_requires_separate_mode(self):
        workflow = (scan.tasks.ROOT / ".github/workflows/simd-scan.yml").read_text(encoding="utf-8")
        self.assertIn('if [[ "$GITHUB_EVENT_NAME" == workflow_dispatch && "$LONG_BUFFERS" == true ]]', workflow)
        self.assertIn("options+=(--long-buffers)", workflow)
        with tempfile.TemporaryDirectory() as folder, patch.object(scan.tasks, "hosted", return_value=True), \
                patch.object(scan, "collect", return_value={}) as collect, \
                patch.object(scan, "long_summary", return_value="long") as summary:
            args = ["--long-buffers", "--output", str(Path(folder) / "raw"), "--summary", str(Path(folder) / "md")]
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                scan.main([*args, "--smoke"])
            collect.assert_not_called()
            scan.main(args)
            collect.assert_called_once_with(False, long_buffers=True, records=False, capture_dir=None)
            summary.assert_called_once_with({})

    def test_count_controls_balance_positions_and_neighbours(self):
        names = scan.NEWLINE_EXPORTS
        orders = [scan.pass_order(names, turn) for turn in range(len(names))]
        for column in zip(*orders, strict=True):
            self.assertCountEqual(column, names)
        self.assertCountEqual([pair for order in orders for pair in zip(order, order[1:])],
                              [(a, b) for a in names for b in names if a != b])

    def test_records_check_boundaries_and_correct_outputs(self):
        self.assertEqual(scan.record_answers(b",,x,\nx\n,"), {"newline": 2, "split": 15})
        self.assertEqual(scan.record_answers(b"," * 100000)["split"], 5000050000)
        source = scan.SOURCE.read_text(encoding="utf-8")
        for name in scan.RECORD_EXPORTS:
            self.assertIn(f'export extern "C" fn {name}(data: []u8) -> u64', source)
        library = mock_records(Mock())
        functions = scan.slice_exports(library, scan.RECORD_EXPORTS, ctypes.c_uint64)
        self.assertGreater(scan.check_records(functions), 500)
        for name in scan.RECORD_EXPORTS:
            self.assertEqual(functions[name].argtypes, [ctypes.c_void_p, ctypes.c_size_t])
            self.assertIs(functions[name].restype, ctypes.c_uint64)
            sizes = {call.args[1] for call in functions[name].call_args_list}
            self.assertEqual(sizes, set(range(66)) | {128} | ({100000} if name in scan.SPLIT_EXPORTS else set()))
        self.assertEqual([data.index(b",") for data in scan.record_probes(b",") if len(data) == 128],
                         list(range(128)))

    def test_records_reject_boundary_error_before_timing(self):
        library = mock_records(Mock())
        correct = library.split_256.side_effect
        library.split_256.side_effect = lambda addr, n: correct(addr, n) + (n == 32)
        with patch.object(scan.time, "perf_counter_ns") as clock, self.assertRaisesRegex(ValueError, "split_256"):
            scan.measure_records(library)
        clock.assert_not_called()

    def test_records_validate_timed_samples(self):
        library = mock_records(Mock())
        correct = library.newline_128.side_effect
        calls = 0

        def fail_timed(address, size):
            nonlocal calls
            if size == 131:
                calls += 1
            return correct(address, size) + (calls > 1)

        library.newline_128.side_effect = fail_timed
        with patch.object(scan, "BUFFERS", ((131, True),)), self.assertRaisesRegex(ValueError, "newline_128"):
            scan.measure_records(library)
        self.assertEqual(calls, 2)

    def test_records_size_alignment_and_raw_passes(self):
        library = mock_records(Mock())
        with patch.object(scan, "BUFFERS", ((128, False), (131, True))), \
                patch.object(scan.time, "perf_counter_ns", side_effect=count()):
            report = scan.measure_records(library)
        self.assertEqual(report["format"], "crank.simd-scan.records.v1")
        self.assertEqual([(case["bytes"], case["address_mod_64"], case["kind"]) for case in report["cases"]],
                         [(size, offset, kind) for size in (128, 131)
                          for offset in (0, 1, 15, 31, 63) for kind in ("newline", "split")])
        for case in report["cases"]:
            names = scan.RECORD_GROUPS[case["kind"]]
            self.assertEqual(list(case["rows"]), list(names))
            self.assertGreater(case["verified_result"], 0)
            for column in zip(*report["orders"][case["kind"]], strict=True):
                self.assertCountEqual(column, (12 // len(names)) * names)
            for name in names:
                self.assertEqual(getattr(library, name).call_args_list, getattr(library, names[0]).call_args_list)
                row = case["rows"][name]
                self.assertEqual(row["samples_ns"], [1] * 12)
                self.assertEqual(row["paired_speedup"], 1)
                self.assertEqual(row["faster_than_scalar"], 0)
        report["runner"] = {"architecture": "synthetic", "cpu_model": "synthetic"}
        self.assertIn("| `split_256` | 131 | 63 |", scan.records_summary(report))

    def test_records_workflow_and_capture(self):
        workflow = (scan.tasks.ROOT / ".github/workflows/simd-scan.yml").read_text(encoding="utf-8")
        self.assertIn("options+=(--records)", workflow)
        with tempfile.TemporaryDirectory() as folder, patch.object(scan.tasks, "hosted", return_value=True), \
                patch.object(scan.tasks, "runner", return_value={"architecture": "a", "cpu_model": "b"}), \
                patch.object(scan.tasks, "invoke"), patch.object(scan.ctypes, "CDLL", return_value=mock_records(Mock())), \
                patch.object(scan, "BUFFERS", ((128, False),)), \
                patch("tools.bench.simd_scan_capture.capture") as capture:
            directory = Path(folder)
            summary, output = directory / "md", directory / "raw"
            args = ["--records", "--output", str(output), "--summary", str(summary), "--capture-dir", folder]
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                scan.main([*args, "--long-buffers"])
            capture.assert_not_called()

            def fake_build(command, deadline, limit):
                command[-1].mkdir()
                (command[-1] / "module.so").write_bytes(b"fixture")

            scan.tasks.invoke.side_effect = fake_build
            scan.main(args)
            report = json.loads(output.read_text(encoding="utf-8"))
            self.assertIn("Newline counts", summary.read_text(encoding="utf-8"))
            capture.assert_called_once()
            self.assertEqual(capture.call_args.args[1:], (directory, report["module_sha256"],
                                                           scan.EXPORTS + scan.LONG_EXPORTS + scan.RECORD_EXPORTS))
