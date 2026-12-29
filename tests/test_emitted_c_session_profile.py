"""Contracts for bounded emitted-C cProfile artifacts."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class EmittedCSessionProfileTests(unittest.TestCase):
    def test_small_strict_profile_is_separate_and_checks_fresh_parity(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "profile"
            result = subprocess.run(
                [sys.executable, "-I", "-S", str(ROOT / "crank_lang/incremental/compiler_bootstrap.py"),
                 str(ROOT / "tools/profiling/profile_emitted_c_session.py"), "--output-dir", str(output),
                 "--lines", "40", "--modules", "2"],
                cwd=ROOT, capture_output=True, text=True, timeout=90)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            report = json.loads((output / "profile.json").read_text())
            self.assertEqual(report["phase"], "profile")
            self.assertEqual([item["scenario"] for item in report["receipts"]],
                             ["cold", "unchanged", "leaf-body"])
            self.assertEqual([item["body_hits"] for item in report["receipts"]], [0, 2, 1])
            self.assertEqual([item["eligible_bodies_emitted"] for item in report["receipts"]],
                             [2, 0, 1])
            for receipt in report["receipts"]:
                profile = json.loads(Path(receipt["profile"]).read_text())
                self.assertFalse(profile["cprofile_is_timing_benchmark"])
                self.assertEqual(profile["profiled_call"], "CEmissionSession.compile")
                self.assertTrue(profile["functions_by_cumulative_time"])
                self.assertEqual(profile["ir_sha256"], receipt["ir_sha256"])
                self.assertEqual(profile["emitted_bundle_sha256"],
                                 receipt["emitted_bundle_sha256"])

    def test_module_profile_checks_fresh_parity_and_reports_reuse(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "profile"
            result = subprocess.run(
                [sys.executable, "-I", "-S", str(ROOT / "crank_lang/incremental/compiler_bootstrap.py"),
                 str(ROOT / "tools/profiling/profile_emitted_c_session.py"), "--output-dir", str(output),
                 "--lines", "40", "--modules", "2", "--module"],
                cwd=ROOT, capture_output=True, text=True, timeout=90)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            report = json.loads((output / "profile.json").read_text())
            self.assertEqual(report["phase"], "profile")
            self.assertEqual(report["format"], "crank.module-emitted-c-profile.v1")
            receipts = report["receipts"]
            self.assertGreater(receipts[1]["body_hits"], 0)
            self.assertEqual([item["scenario"] for item in receipts],
                             ["cold", "unchanged", "leaf-body"])
            self.assertEqual([item["checked"] for item in receipts], [4, 0, 1])
            self.assertEqual([item["reused"] for item in receipts], [0, 4, 3])
            for receipt in receipts:
                profile = json.loads(Path(receipt["profile"]).read_text())
                self.assertFalse(profile["cprofile_is_timing_benchmark"])
                self.assertEqual(profile["profiled_call"], "ModuleEditSession.compile")
                self.assertTrue(profile["functions_by_cumulative_time"])
                self.assertIsNone(receipt["fallback"])
                for key in ("checked", "reused", "fallback", "body_hits", "eligible_bodies_emitted"):
                    self.assertEqual(profile["counters"][key], receipt[key])
                self.assertEqual(receipt["ir_verification"], "program_join.verify")
                self.assertEqual(receipt["emitted_bundle_sha256"],
                                 receipt["reference_emitted_bundle_sha256"])
                for key in ("ir_verification", "ir_sha256", "reference_ir_sha256",
                            "emitted_bundle_sha256", "reference_emitted_bundle_sha256"):
                    self.assertEqual(profile[key], receipt[key])
            for key in ("reference_ir_sha256", "emitted_bundle_sha256"):
                self.assertEqual(receipts[0][key], receipts[1][key])
                self.assertNotEqual(receipts[1][key], receipts[2][key])

    def test_cli_rejects_workloads_above_hosted_bound(self):
        result = subprocess.run(
            [sys.executable, "-I", "-S", str(ROOT / "crank_lang/incremental/compiler_bootstrap.py"),
             str(ROOT / "tools/profiling/profile_emitted_c_session.py"), "--output-dir", "/tmp/unused-profile",
             "--lines", "10001"],
            cwd=ROOT, capture_output=True, text=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("profile bounds", result.stderr)


if __name__ == "__main__":
    unittest.main()
