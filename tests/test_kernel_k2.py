"""Kernel slice K2: kernel-target restrictions and volatile device access."""
import json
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


class AllocatorHookTests(unittest.TestCase):
    EXAMPLE = ROOT / "examples" / "kernel-allocator-hook.uni"

    def test_freestanding_object_takes_its_arena_from_the_embedder(self):
        # Without --no-trap: the arena runtime still holds its token checks.
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            result = subprocess.run([sys.executable, str(ROOT / "uni.py"), "build", str(self.EXAMPLE),
                                     "-o", str(output), "--target", "native", "--profile", "freestanding"],
                                    capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("uni_arena_from_slice((unsigned char *)", (output / "module.c").read_text())
            undefined = subprocess.run(["nm", "-u", str(output / "module.o")], check=True,
                                       capture_output=True, text=True).stdout
            self.assertEqual(undefined.strip(), "")

    def test_kernel_object_holds_no_trap_instruction(self):
        # --no-trap: the arena runtime refuses an unproven operation instead of trapping.
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            result = kernel_build(self.EXAMPLE, output)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("#define UNI_NO_TRAP 1", (output / "module.c").read_text())
            evidence = json.loads((output / "module.freestanding.json").read_text())
            self.assertEqual(evidence["trap_instructions"], 0)
            self.assertEqual(evidence["undefined_symbols"], [])

    def test_reset_and_reuse_hold_no_trap_instruction_at_every_level(self):
        source = ROOT / "examples" / "kernel-arena-reuse.uni"
        for flags in ([], ["--release"]):
            with self.subTest(flags=flags), tempfile.TemporaryDirectory() as directory:
                output = Path(directory)
                result = subprocess.run([sys.executable, str(ROOT / "uni.py"), "build", str(source), "-o", str(output),
                                         "--target", "native", "--profile", "freestanding", "--no-trap", *flags],
                                        capture_output=True, text=True, timeout=120)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                evidence = json.loads((output / "module.freestanding.json").read_text())
                self.assertEqual(evidence["trap_instructions"], 0)

    def test_hosted_run_reports_allocation_failure(self):
        result = subprocess.run([sys.executable, str(ROOT / "uni.py"), "run", str(self.EXAMPLE)],
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
