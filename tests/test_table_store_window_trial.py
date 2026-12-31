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
            width = int(command[2])
            if "--limit" in command:
                stats = (f"table_store: leaf window fills=1 fetched={width} used=1 "
                         f"wasted={width - 1} retries=0\n").encode()
                return subprocess.CompletedProcess(command, 0, b"k000000000\tvalue-000000000\n", stats)
            return subprocess.CompletedProcess(command, 2, b"", diagnostic)

        diagnostic = b"table_store: page 2 is damaged: its checksum is wrong\n"
        with tempfile.TemporaryDirectory() as work, patch.object(trial.subprocess, "run", side_effect=read) as mock:
            trial.check_corrupt_neighbor("program", Path(work))
            self.assertEqual(mock.call_count, 4)
            damaged = (Path(work) / "damaged.db").read_bytes()
            with self.assertRaises(oracle.Damaged):
                oracle.Reading(damaged)
            diagnostic = b"unrelated failure"
            with self.assertRaisesRegex(RuntimeError, "failed to diagnose"):
                trial.check_corrupt_neighbor("program", Path(work))

    def test_timing_pairs_exclude_warmup_and_account_for_sparse_waste(self):
        elapsed = iter((500, 300, 30, 10, 20, 40))

        def scan(command, folder, expected, fixture, digest, *, window):
            width = int(command[2])
            window.update(fills=8, fetched=8 * width, used=8, wasted=8 * (width - 1), retries=0)
            return next(elapsed)

        with tempfile.TemporaryDirectory() as work, patch.object(trial.measure_scan, "run_scan", side_effect=scan):
            report = trial.measure_layout("program", Path(work), 8, "sparse", 2)
        self.assertEqual([[row["width"] for row in pair] for pair in report["passes"]], [[1, 4], [4, 1]])
        self.assertEqual(report["summary"]["window_1"]["median_ns"], 35)
        self.assertEqual(report["summary"]["window_4"]["median_ns"], 15)
        self.assertEqual(report["paired_speedups"], [3, 2])
        self.assertEqual(report["median_paired_speedup"], 2.5)
        self.assertEqual(report["passes"][1][0]["wasted_bytes"], 24 * oracle.PAGE)
        self.assertEqual(report["passes"][1][1]["wasted_bytes"], 0)

    def test_count_check_applies_to_timed_samples(self):
        def scan(command, folder, expected, fixture, digest, *, window):
            width = int(command[2])
            window.update(fills=8 // width, fetched=8, used=8, wasted=0, retries=0)
            if simulate.call_count == 4:
                window.update(fills=3, fetched=12, wasted=4)
            return 100

        with tempfile.TemporaryDirectory() as work, patch.object(
                trial.measure_scan, "run_scan", side_effect=scan) as simulate:
            with self.assertRaisesRegex(RuntimeError, "sequential window 4"):
                trial.measure_layout("program", Path(work), 8, "sequential", 2)
            self.assertEqual(simulate.call_count, 4)
