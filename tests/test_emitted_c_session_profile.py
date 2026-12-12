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
                [sys.executable, "-I", "-S", str(ROOT / "crank_lang/incremental/semantic_session.py"),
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

    def test_cli_rejects_workloads_above_hosted_bound(self):
        result = subprocess.run(
            [sys.executable, "-I", "-S", str(ROOT / "crank_lang/incremental/semantic_session.py"),
             str(ROOT / "tools/profiling/profile_emitted_c_session.py"), "--output-dir", "/tmp/unused-profile",
             "--lines", "10001"],
            cwd=ROOT, capture_output=True, text=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("profile bounds", result.stderr)


if __name__ == "__main__":
    unittest.main()
