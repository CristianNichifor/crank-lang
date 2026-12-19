"""The native narrow-add experiment is local to a single uncached emitter."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from crank_lang.backends.c.backend import CBackend
from crank_lang.frontend.modules import compile_path


FIXTURE = Path(__file__).resolve().parents[1] / "tools/checks/simd_native_probe"


class NativeSimdTests(unittest.TestCase):
    def setUp(self):
        _, self.checker, diagnostics, _ = compile_path(FIXTURE / "integer.crk")
        self.assertEqual(diagnostics, [])

    def generate(self, **options):
        return CBackend(self.checker, profile="freestanding", **options).generate()

    def test_only_narrow_integer_adds_use_unsigned_vector_lanes(self):
        scalar, original = self.generate()
        narrow, manifest = self.generate(experimental_narrow_add=True)
        self.assertEqual(original, manifest)
        self.assertNotIn("vector_size(", scalar)
        self.assertEqual(narrow.count("vector_size(16)"), 4)
        for bits in (8, 16):
            self.assertEqual(narrow.count(f"typedef uni_u{bits} u_vector_"), 2)
        self.assertEqual(self.generate(), (scalar, original))

    def test_emission_reuse_cannot_mix_variants(self):
        with self.assertRaisesRegex(ValueError, "must be a bool"):
            self.generate(experimental_narrow_add="false")
        with self.assertRaisesRegex(ValueError, "uncached emission"):
            self.generate(experimental_narrow_add=True, _function_emission_reuse=object())

    @unittest.skipUnless(shutil.which("clang"), "requires Clang")
    def test_native_oracle_and_wasm_fallback(self):
        narrow, _ = self.generate(experimental_narrow_add=True)
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "narrow.c"
            source.write_text(narrow, encoding="utf-8")
            exe = Path(folder) / "probe.exe"
            subprocess.run(["clang", "-O2", "-std=c11", source, FIXTURE / "harness.c", "-o", exe],
                           check=True, timeout=60)
            result = subprocess.run([exe], capture_output=True, text=True, check=True, timeout=30)
            self.assertIn("all wrapping results matched", result.stdout)
            wasm = subprocess.run(["clang", "--target=wasm32", "-ffreestanding", "-E", "-P", source],
                                  capture_output=True, check=True, timeout=30)
            self.assertNotIn(b"u_vector_", wasm.stdout)
