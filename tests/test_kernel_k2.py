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


class VolatileRegisterTests(unittest.TestCase):
    def test_kernel_object_has_one_volatile_load_and_store(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            result = kernel_build(ROOT / "examples" / "kernel-mmio-register.uni", output)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            source = (output / "module.c").read_text()
            self.assertEqual(source.count("*(volatile uni_u32 *)"), 2)
            undefined = subprocess.run(["nm", "-u", str(output / "module.o")], check=True,
                                       capture_output=True, text=True).stdout
            self.assertEqual(undefined.strip(), "")

    def test_hosted_access_traps_without_device_memory(self):
        program = (
            'import "base:ptr"\n'
            'fn main() -> i32 {\n'
            '    unsafe {\n'
            '        let status = ptr.from_address(u32, 4096)\n'
            '        print(ptr.read_volatile(status))\n'
            '    }\n'
            '    return 0\n'
            '}\n')
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "hosted.uni"
            source.write_text(program)
            result = subprocess.run([sys.executable, str(ROOT / "uni.py"), "run", str(source)],
                                    capture_output=True, text=True, timeout=120)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("error[R030]", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
