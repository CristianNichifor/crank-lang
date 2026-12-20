"""Instrumented native tests report emitted line hits independently of the interpreter."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import unittest

from crank_lang.tooling.native_coverage import NativeLines

ROOT = Path(__file__).resolve().parents[1]
MAIN = Path("tests/fixtures/coverage/main.crk")
TRAPS = Path("tests/fixtures/test-traps.crk")


def run(file, *args, status=0):
    result = subprocess.run([sys.executable, ROOT / "crank", "test", file, "--native-coverage", *args],
                            cwd=ROOT, capture_output=True, text=True, timeout=120)
    if result.returncode != status: raise AssertionError((result.returncode, result.stdout, result.stderr))
    return result


class NativeCoverageTests(unittest.TestCase):
    def test_requires_native_without_doc_tests(self):
        for args in ([], ["--backend", "all"], ["--backend", "native", "--docs"]):
            self.assertIn("--native-coverage requires --backend native", run(MAIN, *args, status=2).stderr)

    def test_json_stays_machine_readable_before_a_test_can_run(self):
        for file, flags, detail in (
            (MAIN, ["--filter", "no such test"], "matches none"),
            (Path("tests/reject/allocator-missing.crk"), [], "E108"),
            (MAIN.with_name("absent-coverage-file.crk"), [], "absent-coverage-file.crk"),
        ):
            with self.subTest(file=file):
                failed = run(file, "--backend", "native", "--json", *flags, status=1)
                result = json.loads(failed.stdout)
                self.assertFalse(result["ok"])
                self.assertNotIn("native_coverage", result)
                self.assertEqual(result["failed"], [])
                self.assertIn(detail, result["diagnostics"][0])

    def test_zero_sites_and_bad_bitmap(self):
        lines = NativeLines(MAIN)
        lines.collect(b"\0")
        self.assertEqual(lines.report(), dict(lines=0, covered=0, files=[]))
        for bad in (b"", b"\x00\x01", b"\xff"):
            with self.assertRaises(ValueError): lines.collect(bad)

    @unittest.skipUnless(shutil.which("clang"), "requires Clang")
    def test_native_instrumentation_keeps_module_sites_separate(self):
        result = json.loads(run(MAIN, "--backend", "native", "--json").stdout)
        self.assertTrue(result["ok"])
        self.assertNotIn("coverage", result)
        self.assertEqual(result["native_coverage"], dict(lines=10, covered=6, files=[
            dict(file=str(MAIN), lines=6, covered=4, missed=[7, 12]),
            dict(file=str(MAIN.with_name("helper.crk")), lines=4, covered=2, missed=[5, 11])]))
        self.assertIn("native coverage: 6/10 emitted statement lines (60.0%)", result["output"])

    @unittest.skipUnless(shutil.which("clang"), "requires Clang")
    def test_trapping_and_returning_children_contribute_to_one_report(self):
        result = json.loads(run(TRAPS, "--backend", "native", "--json", "--filter", "index",
                                "--memory-limit", "65536").stdout)
        self.assertIn("before the trap", result["output"])
        self.assertIn("[native] 2/2 tests passed", result["output"])
        report = result["native_coverage"]
        self.assertEqual(report["covered"], 5)
        missed = report["files"][0]["missed"]
        self.assertIn(7, missed)
        self.assertTrue({3, 4, 19, 20, 23}.isdisjoint(missed))

    @unittest.skipUnless(shutil.which("clang"), "requires Clang")
    def test_instrumentation_preserves_failures(self):
        result = json.loads(run(TRAPS.with_name("test-failures.crk"), "--backend", "native", "--json",
                                "--filter", "no trap", status=1).stdout)
        self.assertFalse(result["ok"])
        self.assertEqual(len(result["failed"]), 1)
        self.assertEqual(result["native_coverage"]["covered"], 3)
