"""Public native SIMD selection, execution and object reuse."""
import json
from pathlib import Path
import platform
import re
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


def vector_blends(ir, lanes, width):
    """Count packed selects, including Clang 20's complementary bit masks."""
    shape = f"<{lanes} x i{width}>"
    # Within each function Clang names temporary SSA values with numbers.
    # Require both halves of a blend to reach the same OR, so an unrelated
    # integer operation (such as clearing a sign bit) cannot satisfy the test.
    pattern = re.compile(
        rf"(?P<inverse>%\d+) = xor {shape} (?P<mask>%\d+), [^\n]*-1[^\n]*\n"
        rf"(?:[ \t]*%\d+ = bitcast [^\n]+\n)*"
        rf"[ \t]*(?P<left>%\d+) = and {shape} %\d+, (?P=inverse)\s+"
        rf"(?P<right>%\d+) = and {shape} %\d+, (?P=mask)\s+"
        rf"%\d+ = or {shape} (?P=left), (?P=right)\b"
    )
    return ir.count(f"select <{lanes} x i1>".encode()) + len(pattern.findall(ir.decode()))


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
    def test_float_vectors_keep_ieee_semantics(self):
        source = ROOT / "tests/pass/simd-float.crk"
        sqrt_check = b"__has_builtin(__builtin_elementwise_sqrt)"
        has_sqrt = subprocess.check_output(["clang", "-E", "-P", "-x", "c", "-"], input=sqrt_check + b"\n",
                                           timeout=30).strip() == b"1"
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            for options in (["--scalar"], [], ["--native-simd", "--release"]):
                with self.subTest(options=options):
                    subprocess.run([sys.executable, ROOT / "crank", "build", source, "-o", output,
                                    "--target", "native", "--native-artifact", "exe", *options],
                                   check=True, capture_output=True, timeout=60)
                    subprocess.run([output / host_target().program_name], check=True, timeout=30)
                    # Inspect unoptimized IR, where scalar loops have not yet
                    # been auto-vectorized and constant inputs have not folded.
                    emit_ir = ["clang", "-S", "-emit-llvm", "-O0", "-std=c11", "-ffp-contract=off",
                               "-fno-fast-math", "-o", "-"]
                    ir = subprocess.check_output([*emit_ir, output / "module.c"], timeout=30)
                    enabled = "--scalar" not in options
                    for name in (b"reduce_min", b"reduce_max"):
                        bodies = re.findall(rb"^define [^\n]+@u_function_core_simd_float_" + name
                                            + rb"_[0-9a-f]+[^\n]*\{\r?\n(.*?)^\}", ir, re.M | re.S)
                        self.assertTrue(bodies, name)
                        packed = [body for body in bodies if b"shufflevector <4 x float>" in body]
                        self.assertEqual(len(packed), int(enabled))
                        if enabled:
                            self.assertEqual(packed[0].count(b"fcmp une <4 x float>"), 4)
                            self.assertEqual(vector_blends(packed[0], 4, 32), 4)
                    for shape in (b"<4 x float>", b"<2 x double>"):
                        for op in (b"fadd", b"fsub", b"fmul", b"fdiv", b"fcmp oeq", b"fcmp olt", b"fcmp ole"):
                            self.assertEqual(op + b" " + shape in ir, enabled, (op, shape))
                        # Both extrema inspect each input for unordered lanes.
                        self.assertEqual(ir.count(b"fcmp une " + shape), (12 if shape == b"<4 x float>" else 4) if enabled else 0)
                    for lanes, width in ((4, 32), (2, 64)):
                        # select_less uses one blend. Each extremum uses two,
                        # for the ordered choice and the final NaN override.
                        self.assertEqual(vector_blends(ir, lanes, width), (13 if lanes == 4 else 5) if enabled else 0)
                        self.assertEqual(f"and <{lanes} x i{width}>".encode() in ir, enabled)
                        self.assertEqual(f"@llvm.sqrt.v{lanes}f{width}".encode() in ir, enabled and has_sqrt)
                    if not options:
                        # Exercise the fallback even on a compiler with the vector builtin.
                        generated = (output / "module.c").read_bytes()
                        self.assertIn(sqrt_check, generated)
                        fallback = subprocess.check_output([*emit_ir, "-x", "c", "-"],
                                                           input=generated.replace(sqrt_check, b"0"), timeout=30)
                        self.assertNotIn(b"@llvm.sqrt.v", fallback)

    @unittest.skipUnless(shutil.which("clang") and platform.machine().lower() in
                         {"amd64", "x86_64", "aarch64", "arm64"}, "requires x86-64 or AArch64 Clang")
    def test_switch_in_place_preserves_results_and_separates_cache(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            keys = {}
            manifests = set()
            for enabled in (False, True, False, True):
                options = [] if enabled else ["--no-native-simd"]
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
