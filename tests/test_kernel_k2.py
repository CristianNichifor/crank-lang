"""Kernel slice K2: kernel-target restrictions and volatile device access."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
KERNEL_REJECT = ROOT / "tests" / "kernel-reject"


def kernel_build(source, output):
    return subprocess.run([sys.executable, str(ROOT / "uni.py"), "build", str(source), "-o", str(output),
                           "--target", "native", "--profile", "freestanding", "--no-trap"],
                          capture_output=True, text=True, timeout=120)


class KernelTargetRejectTests(unittest.TestCase):
    def test_each_fixture_reports_its_code(self):
        fixtures = sorted(KERNEL_REJECT.glob("*.uni"))
        self.assertTrue(fixtures)
        for fixture in fixtures:
            expected = fixture.read_text().splitlines()[0].split("expect:")[1].split()[0]
            with self.subTest(fixture=fixture.name), tempfile.TemporaryDirectory() as directory:
                result = kernel_build(fixture, Path(directory))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"error[{expected}]", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
