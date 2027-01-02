"""Small in-memory or mocked checks for the hosted leaf-window trial."""
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from applications.table_store import oracle
from applications.table_store.bench import window_trial as trial


class WindowTrialTests(unittest.TestCase):
    def test_equal_output_and_size_across_layouts_and_inner_levels(self):
        for leaves in (8, trial.FANOUT + 4):
            sequences = {}
            for layout in trial.LAYOUTS:
                data, expected = trial.fixture_bytes(leaves, layout)
                reader = oracle.Reading(data)
                self.assertEqual(len(reader.tables[b"items"]), leaves * trial.ROWS)
                self.assertEqual(oracle.scan(reader.tables[b"items"]), expected)
                # Reconstruct the physical order independently from first keys.
                locations = {}
                for number in range(1, leaves + 1):
                    first_key = reader.page(number).cells()[0][6:16]
                    locations[first_key] = number
                order = [locations[key] for key in sorted(locations)]
                stride = 4 if layout == "sparse" else 1
                self.assertEqual(order, [i for start in range(1, stride + 1)
                                         for i in range(start, leaves + 1, stride)])
                sequences[layout] = (len(data), expected)
            self.assertEqual(sequences["sequential"], sequences["sparse"])

    def test_reject_invalid_leaf_layouts(self):
        for count, layout in ((4, "sparse"), (9, "sequential"), (8200, "sparse"), (8, "unknown")):
            with self.assertRaises(ValueError):
                trial.fixture_bytes(count, layout)

    def test_corruption_control_requires_both_the_skip_and_the_diagnostic(self):
        def read(command, cwd, **kwargs):
            if "--limit" in command:
                stats = b""
                if "--scan-window" in command:
                    width = 4 if command[2] == "auto" else int(command[2])
                    stats = (f"table_store: leaf window fills=1 fetched={width} used=1 "
                             f"wasted={width - 1} retries=0\n").encode()
                return subprocess.CompletedProcess(command, 0, b"k000000000\tvalue-000000000\n", stats)
            return subprocess.CompletedProcess(command, 2, b"", diagnostic)

        diagnostic = b"table_store: page 2 is damaged: its checksum is wrong\n"
        with tempfile.TemporaryDirectory() as work, patch.object(trial.subprocess, "run", side_effect=read) as mock:
            trial.check_corrupt_neighbor("program", Path(work))
            self.assertEqual(mock.call_count, 8)
            damaged = (Path(work) / "damaged.db").read_bytes()
            with self.assertRaises(oracle.Damaged):
                oracle.Reading(damaged)
            diagnostic = b"unrelated failure"
            with self.assertRaisesRegex(RuntimeError, "failed to diagnose"):
                trial.check_corrupt_neighbor("program", Path(work))

    def test_timing_pairs_exclude_warmup_and_account_for_sparse_waste(self):
        elapsed = iter((600, 500, 300, 200, 60, 30, 10, 20, 10, 20, 40, 20))

        def scan(command, folder, expected, fixture, digest, *, window, output_dir):
            if "--scan-window" not in command:
                self.assertEqual(command, ["program", "sparse.db", "scan", "items"])
                return next(elapsed)
            width = 1 if command[2] == "auto" else int(command[2])
            window.update(fills=8, fetched=8 * width, used=8, wasted=8 * (width - 1), retries=0)
            return next(elapsed)

        with tempfile.TemporaryDirectory() as work, patch.object(trial.measure_scan, "run_scan", side_effect=scan):
            report = trial.measure_layout("program", Path(work), 8, "sparse", 2)
        self.assertEqual([[row["width"] for row in pair] for pair in report["passes"]], [
            [None, 1, 4, "auto"], ["auto", 4, 1, None]])
        self.assertEqual(report["summary"]["cache"]["median_ns"], 40)
        self.assertEqual(report["passes"][0][0], {"reader": "cache", "width": None, "wall_ns": 60})
        self.assertEqual(report["summary"]["window_1"]["median_ns"], 35)
        self.assertEqual(report["summary"]["window_4"]["median_ns"], 15)
        pairs = report["comparisons"]
        self.assertEqual(pairs["window_1_over_window_4"]["paired_speedups"], [3, 2])
        self.assertEqual(pairs["window_1_over_window_4"]["median_paired_speedup"], 2.5)
        self.assertEqual(pairs["cache_over_window_1"]["paired_speedups"], [2, 0.5])
        self.assertEqual(pairs["cache_over_window_4"]["paired_speedups"], [6, 1])
        self.assertEqual(pairs["cache_over_window_4"]["candidate_wins"], 1)
        self.assertEqual(pairs["cache_over_window_auto"]["paired_speedups"], [3, 2])
        self.assertEqual(report["passes"][1][1]["wasted_bytes"], 24 * oracle.PAGE)
        self.assertEqual(report["passes"][1][0]["wasted_bytes"], 0)

    def test_reader_precedence_balances_each_pair_and_rotates_positions(self):
        orders = [trial.timed_order(i) for i in range(12)]
        self.assertEqual(len(set(map(tuple, orders))), 12)
        for column in zip(*orders):
            self.assertCountEqual(column, list(trial.READERS) * 3)
        for forward, reverse in zip(orders[::2], orders[1::2]):
            self.assertCountEqual(forward, [None, 1, 4, "auto"])
            self.assertEqual(reverse, forward[::-1])

    def test_ordinary_cache_requires_exact_bytes_silence_and_unchanged_fixture(self):
        def read(command, cwd, stdout, stderr, **kwargs):
            self.assertEqual(command, ["program", "sequential.db", "scan", "items"])
            self.assertEqual(stderr, subprocess.PIPE)
            stdout.write((cwd / "sequential.out").read_bytes() + extra)
            if mutate:
                (cwd / "sequential.db").write_bytes(b"changed")
            return subprocess.CompletedProcess(command, 0, None, message)

        for extra, message, mutate, reason in ((b"x", b"", False, "stdout"),
                                                (b"", b"warning", False, "unexpected cache"),
                                                (b"", b"", True, "fixture contents changed")):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as work, patch.object(
                    trial.subprocess, "run", side_effect=read):
                with self.assertRaisesRegex(RuntimeError, reason):
                    trial.measure_layout("program", Path(work), 8, "sequential", 2)

    def test_second_input_directory_keeps_output_in_workspace_and_requires_same_data(self):
        def scan(command, folder, expected, fixture, digest, *, window, output_dir):
            self.assertEqual(folder, fixture.parent)
            self.assertEqual(output_dir, expected.parent)
            self.assertEqual(output_dir, Path(work))
            if "--scan-window" in command:
                width = (4 if fixture.stem == "sequential" else 1) if command[2] == "auto" else int(command[2])
                fills = 8 if fixture.stem == "sparse" else 8 // width
                window.update(fills=fills, fetched=fills * width, used=8, wasted=fills * width - 8, retries=0)
            return 100

        with tempfile.TemporaryDirectory() as work, tempfile.TemporaryDirectory() as tmp, patch.object(
                trial.measure_scan, "run_scan", side_effect=scan), patch.object(trial, "filesystem", return_value="fs"):
            first, second = [trial.measure_filesystem("program", Path(work), 8, 2, Path(path)) for path in (work, tmp)]
            self.assertTrue((Path(tmp) / "sparse.db").is_file())
            trial.check_matched_inputs(first, second)
            for field in ("fixture_sha256", "stdout_sha256"):
                with patch.dict(second["cases"]["sparse"], {field: "changed"}):
                    with self.assertRaisesRegex(RuntimeError, field):
                        trial.check_matched_inputs(first, second)

    def test_auto_rejects_fixed_width_behavior_on_the_wrong_layout(self):
        for layout, fills, fetched in (("sequential", 8, 8), ("sparse", 8, 32)):
            with self.subTest(layout=layout), self.assertRaisesRegex(RuntimeError, f"{layout} window auto"):
                trial.check_pages(dict(fills=fills, fetched=fetched, used=8, wasted=fetched - 8, retries=0),
                                  8, layout, "auto")

    def test_count_check_applies_to_timed_samples(self):
        def scan(command, folder, expected, fixture, digest, *, window, output_dir):
            if "--scan-window" not in command:
                return 100
            width = 4 if command[2] == "auto" else int(command[2])
            window.update(fills=8 // width, fetched=8, used=8, wasted=0, retries=0)
            if simulate.call_count == 7:
                window.update(fills=3, fetched=12, wasted=4)
            return 100

        with tempfile.TemporaryDirectory() as work, patch.object(
                trial.measure_scan, "run_scan", side_effect=scan) as simulate:
            with self.assertRaisesRegex(RuntimeError, "sequential window 4"):
                trial.measure_layout("program", Path(work), 8, "sequential", 2)
            self.assertEqual(simulate.call_count, 7)
