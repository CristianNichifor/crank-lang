"""Public native SIMD selection, execution and object reuse."""
import json
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import build
from crank_lang.backends.c.native_build import host_target


ROOT = Path(__file__).resolve().parents[1]
PROGRAM = ROOT / "tests/pass/simd-int.crk"


class NativeSimdCliTests(unittest.TestCase):
    def command(self, output, *options):
        return subprocess.run([sys.executable, ROOT / "crank", "build", PROGRAM, "-o", output, *options],
                              text=True, capture_output=True, timeout=60)

    def test_only_hosted_native_compilation(self):
        with tempfile.TemporaryDirectory() as folder:
            for options in ((), ("--target", "wasm"), ("--target", "wasm", "--wasm-backend", "direct"),
                            ("--target", "windows-msvc", "--emit", "c"), ("--target", "native", "--emit", "c"),
                            ("--target", "native", "--profile", "freestanding"),
                            ("--target", "native", "--profile", "bounded", "--memory-limit", "1MiB"),
                            ("--target", "native", "--wasm-backend", "direct")):
                with self.subTest(options=options):
                    result = self.command(folder, "--native-simd", *options)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("--native-simd requires", result.stderr)
                    self.assertFalse(list(Path(folder).iterdir()))

    def test_backend_checks_before_emission(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(ValueError, "must be a bool"):
                build(None, folder, "native", native_simd=1)
            with self.assertRaisesRegex(ValueError, "experimental SIMD"):
                build(None, folder, "native", native_simd=True, experimental_add64=True)
            with self.assertRaisesRegex(ValueError, "--native-simd requires"):
                build(None, folder, "both", native_simd=True)
            with patch("platform.machine", return_value="riscv64"), self.assertRaisesRegex(ValueError, "riscv64"):
                build(None, folder, "native", native_simd=True)
            self.assertFalse(list(Path(folder).iterdir()))

    @unittest.skipUnless(shutil.which("clang") and platform.machine().lower() in
                         {"amd64", "x86_64", "aarch64", "arm64"}, "requires x86-64 or AArch64 Clang")
    def test_switch_in_place_preserves_results_and_separates_cache(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            keys = {}
            manifests = set()
            for enabled in (False, True, False, True):
                options = ["--native-simd"] if enabled else []
                result = self.command(output, "--target", "native", "--release", "--native-lto", "none",
                                      "--native-artifact", "exe", *options)
                self.assertEqual(result.returncode, 0, result.stderr)
                source = (output / "module.c").read_text()
                # main wraps add, subtract and multiply, then compares the result.
                self.assertEqual(source.count("vector_size(16)"), 4 if enabled else 0)
                self.assertEqual("__builtin_reduce_and" in source, enabled)
                manifests.add((output / "module.json").read_bytes())
                facts = json.loads((output / "build.json").read_text())
                self.assertEqual("-DUNI_NATIVE_SIMD=1" in facts["compile"], enabled)
                cache = json.loads((output / ".native-cache/build.json").read_text())
                current = {unit["key"] for unit in cache["units"]}
                self.assertTrue(current)
                for unit in cache["units"]:
                    self.assertEqual(unit["reused"], enabled in keys)
                self.assertEqual(keys.setdefault(enabled, current), current)
                exe = output / host_target().program_name
                subprocess.run([exe], check=True, timeout=30)
            self.assertTrue(keys[False].isdisjoint(keys[True]))
            self.assertEqual(len(manifests), 1)
