"""Small deterministic tests for the full-scan benchmark harness."""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from applications.table_store.bench import measure_scan


class ScanBenchmarkTests(unittest.TestCase):
    def test_fixed_workload_matches_existing_batch_and_sorted_model(self):
        with tempfile.TemporaryDirectory() as folder:
            puts, expected = measure_scan.make_workload(Path(folder), 3)
            self.assertEqual(puts.read_bytes(), (
                b"put\titems\tkey623347347957\tvalue-0\n"
                b"put\titems\tkey884107995871\tvalue-1\n"
                b"put\titems\tkey071999863748\tvalue-2\n"
            ))
            self.assertEqual(expected.read_bytes(), (
                b"key071999863748\tvalue-2\n"
                b"key623347347957\tvalue-0\n"
                b"key884107995871\tvalue-1\n"
            ))

    def test_window_reports_count_unused_pages_and_reject_bad_totals(self):
        line = b"table_store: leaf window fills=2 fetched=8 used=5 wasted=3 retries=0\n"
        self.assertEqual(measure_scan.parse_window(line, 4),
                         {"fills": 2, "fetched": 8, "used": 5, "wasted": 3, "retries": 0})
        for bad in (b"", line.replace(b"wasted=3", b"wasted=2"), line.replace(b"fills=2", b"fills=1")):
            with self.assertRaises(RuntimeError):
                measure_scan.parse_window(bad, 4)
        with self.assertRaises(RuntimeError):
            measure_scan.parse_window(line, 1)

    def test_only_wide_windows_can_retry_and_each_retry_fetches_one_page(self):
        retry = b"table_store: leaf window fills=2 fetched=2 used=2 wasted=0 retries=2\n"
        self.assertEqual(measure_scan.parse_window(retry, 4)["retries"], 2)
        with self.assertRaises(RuntimeError):
            measure_scan.parse_window(retry, 1)
        mixed = b"table_store: leaf window fills=2 fetched=5 used=2 wasted=3 retries=1\n"
        self.assertEqual(measure_scan.parse_window(mixed, 4)["fetched"], 5)
        with self.assertRaises(RuntimeError):
            measure_scan.parse_window(mixed.replace(b"fetched=5 used=2", b"fetched=6 used=3"), 4)

    def test_direct_scan_checks_exact_stdout_and_read_only_fixture(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            fixture = folder / "fixture.db"
            fixture.write_bytes(b"fixture")
            initial = measure_scan.sha256(fixture)
            expected = folder / "expected.out"
            expected.write_bytes(b"key\tvalue\n")
            command = [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'key\\tvalue\\n')"]
            self.assertGreater(measure_scan.run_scan(command, folder, expected, fixture, initial), 0)
            for code in ("print('wrong')", "print('key\\tvalue\\nextra')", "pass"):
                with self.subTest(code=code), self.assertRaisesRegex(RuntimeError, "stdout"):
                    measure_scan.run_scan([sys.executable, "-c", code], folder, expected, fixture, initial)
            command[2] += "; open('fixture.db', 'wb').write(b'changed')"
            with self.assertRaisesRegex(RuntimeError, "fixture contents changed"):
                measure_scan.run_scan(command, folder, expected, fixture, initial)

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("clang"), "native Linux scan comparison")
    def test_compacted_multi_leaf_scan_matches_the_model(self):
        with tempfile.TemporaryDirectory() as scratch:
            folder = Path(scratch) / "scan"
            run = subprocess.run(
                [sys.executable, measure_scan.__file__, folder, "4096", "--runs", "1", "--scan-window"],
                capture_output=True, timeout=180,
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            report = json.loads(run.stdout)
            self.assertEqual(report["fixture_sha256"], measure_scan.sha256(folder / "fixture.db"))
            self.assertGreater(report["fixture_bytes"], 4096 * 4)
            self.assertEqual(set(report["results"]), {"crank", "c_checked"})
            trial = report["scan_window"]["results"]
            one, four = [trial[name]["warmup_leaf_pages"] for name in ("window_1", "window_4")]
            self.assertEqual(one["wasted"], 0)
            self.assertEqual(four["used"], one["used"])
            self.assertLess(four["fills"], one["fills"])
            for result in (*report["results"].values(), *trial.values()):
                self.assertEqual(len(result["wall_ns"]), 1)
            measure_scan.verify_output(folder / "scan.out", folder / "expected.out", "scan")

    def test_wall_and_counter_samples_are_separate_and_alternate(self):
        calls = []

        def run(command, folder, expected, fixture, fixture_hash, counter=None):
            calls.append((command, counter))
            return {"instructions": 6} if counter else 4

        with patch.object(measure_scan, "run_scan", side_effect=run):
            results, unavailable = measure_scan.measure(
                {"crank": "A", "c_checked": "B"}, None, None, None, None, "I", 2,
            )
        self.assertIsNone(unavailable)
        self.assertEqual(calls, [
            ("A", None), ("B", None),
            ("A", None), ("B", None), ("A", "I"), ("B", "I"),
            ("B", None), ("A", None), ("B", "I"), ("A", "I"),
        ])
        for result in results.values():
            self.assertEqual(result["wall_ns"], [4, 4])
            self.assertEqual(result["median_wall_ns"], 4)
            self.assertEqual(result["median_instructions"], 6)

    def test_unavailable_counters_leave_all_wall_samples(self):
        with patch.object(measure_scan, "run_scan", side_effect=[
            1, 2, 3, 4, {"unavailable": "permission denied"}, 5, 6,
        ]):
            results, unavailable = measure_scan.measure(
                {"crank": "A", "c_checked": "B"}, None, None, None, None, "I", 2,
            )
        self.assertEqual(unavailable, "permission denied")
        self.assertEqual(results["crank"]["wall_ns"], [3, 6])
        self.assertEqual(results["c_checked"]["wall_ns"], [4, 5])
        self.assertNotIn("median_instructions", results["crank"])
        self.assertEqual(measure_scan.parse_events("instructions 42\nbranches unavailable denied\n"), {
            "instructions": 42, "branches": {"unavailable": "denied"},
        })
