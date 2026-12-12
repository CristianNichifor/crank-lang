"""Kernel slice K4: native allocator providers stay out of the kernel target.

The provider runtime (c_provider_runtime.h, c_provider_domains.h) includes
<stdlib.h> and aborts on a broken contract, so the kernel target rejects it at
compile time (E721) instead of converting its checks to refusals.
"""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLANG = shutil.which("clang")


def kernel_build(source, output):
    return subprocess.run([sys.executable, str(ROOT / "crank"), "build", str(source), "-o", str(output),
                           "--target", "native", "--profile", "freestanding", "--no-trap"],
                          capture_output=True, text=True, timeout=120)


class KernelProviderRejectTests(unittest.TestCase):
    def assert_rejected(self, text, column):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "case.crk"
            source.write_text(text)
            output = Path(directory) / "out"
            result = kernel_build(source, output)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(f"case.crk:1:{column}: error[E721]: native allocator providers", result.stderr)
            # Rejected before the foreign-object opt-in and before any emission.
            self.assertNotIn("--foreign-object", result.stderr)
            self.assertFalse((output / "module.o").exists())

    def test_provider_declaration_is_rejected(self):
        self.assert_rejected('extern "C" allocator pool;\nexport fn add(x: u32) -> u32 { return x }\n', 1)

    def test_native_allocator_type_without_declaration_is_rejected(self):
        self.assert_rejected("fn helper(a: mut NativeAllocator) {}\n"
                             "export fn add(x: u32) -> u32 { return x }\n", 11)

    def test_hosted_freestanding_keeps_its_e212_rule(self):
        # Outside the kernel target (no --no-trap) the profile rule still applies.
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "case.crk"
            source.write_text('extern "C" allocator pool;\nexport fn add(x: u32) -> u32 { return x }\n')
            result = subprocess.run([sys.executable, str(ROOT / "crank"), "build", str(source),
                                     "-o", str(Path(directory) / "out"), "--target", "native",
                                     "--profile", "freestanding"], capture_output=True, text=True, timeout=120)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("error[E721]", result.stderr)


@unittest.skipUnless(CLANG, "clang is required")
class ProviderHeaderGuardTests(unittest.TestCase):
    def preprocess(self, *defines):
        return subprocess.run([CLANG, "-E", *defines, "-x", "c", str(ROOT / "runtime/c/c_provider_domains.h"), "-o", "-"],
                              capture_output=True, text=True, timeout=60)

    def test_freestanding_definition_stops_the_provider_domains(self):
        result = self.preprocess("-DUNI_FREESTANDING=1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("E721", result.stderr)

    def test_hosted_preprocessing_is_unchanged(self):
        result = self.preprocess()
        self.assertEqual(result.returncode, 0, result.stderr)


class KernelArenaTrapCountTests(unittest.TestCase):
    def test_kernel_arena_object_has_no_provider_runtime_and_no_trap(self):
        for example in ("kernel-allocator-hook.crk", "kernel-arena-reuse.crk"):
            with self.subTest(example=example), tempfile.TemporaryDirectory() as directory:
                output = Path(directory)
                result = kernel_build(ROOT / "examples" / example, output)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                source = (output / "module.c").read_text()
                self.assertNotIn("uni_provider", source)
                self.assertNotIn("uni_native_provider_runtime", source)
                evidence = json.loads((output / "module.freestanding.json").read_text())
                self.assertEqual(evidence["trap_instructions"], 0)
                self.assertEqual(evidence["undefined_symbols"], [])


if __name__ == "__main__":
    unittest.main()
