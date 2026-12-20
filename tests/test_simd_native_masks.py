"""Cross-check native mask packing against scalar Crank and Python lane comparisons."""
import json
import operator
from pathlib import Path
import platform
import shutil
import subprocess
import tempfile
import unittest

from crank_lang.backends.c.backend import build
from crank_lang.backends.c.native_build import host_target
from crank_lang.frontend.modules import compile_path


def mask_program():
    lines = ['import "base:simd"', 'import "core:simd_mask"', '', 'fn main() {']
    expected = []
    for width in (8, 16, 32, 64):
        n = 128 // width
        for signed in (False, True):
            ty = ("i" if signed else "u") + str(width)
            low = -(1 << (width - 1)) if signed else 0
            high = low + (1 << width) - 1
            # Rotate equal and ordered pairs through both ends, even at two lanes.
            pairs = [(low, high), (high, low), (high, high), (low, low)]
            for offset in (0, 1, 2):
                lanes = [pairs[(i + offset) % len(pairs)] for i in range(n)]
                a, b = f"a_{ty}_{offset}", f"b_{ty}_{offset}"
                for name, values in zip((a, b), zip(*lanes)):
                    data = ", ".join(map(str, values))
                    lines.append(f"    let {name} = simd.from_array([{n}]{ty} {{ {data} }})")
                for name, compare in (("equal", operator.eq), ("less", operator.lt), ("less_equal", operator.le)):
                    lines.append(f"    print(simd_mask.{name}({a}, {b}).bits)")
                    expected.append(sum(compare(x, y) << i for i, (x, y) in enumerate(lanes)))
                # Select between different values in every lane, including the signed minimum.
                lane = n - 1
                mask = f"simd_mask.less({a}, {b})"
                selected = f"simd_mask.select({mask}, simd.splat({ty}, {n}, {low}), simd.splat({ty}, {n}, {high}))"
                lines.append(f"    print(simd.extract({selected}, {lane}))")
                expected.append(low if lanes[lane][0] < lanes[lane][1] else high)
    # Every comparison with NaN is unordered, even against the same input.
    lines.extend(["    let f = simd.splat(f32, 4, f32_from_bits(0x7fc0002a))",
                  "    print(simd_mask.less_equal(f, f).bits)", "}"])
    return "\n".join(lines) + "\n", [*expected, 0]


class NativeMaskTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("clang") and platform.machine().lower() in
                         {"amd64", "x86_64", "aarch64", "arm64"}, "requires x86-64 or AArch64 Clang")
    def test_signed_and_unsigned_integer_masks(self):
        source, expected = mask_program()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / "main.crk"
            path.write_text(source)
            _, checker, diagnostics, _ = compile_path(path)
            self.assertEqual(diagnostics, [])
            output = root / "compiled"
            keys = {}
            modes = ((False, True), (True, False), (True, True), (False, True), (True, True))
            for enabled, optimize in modes:
                with self.subTest(native_simd=enabled, optimize=optimize):
                    build(checker, output, target="native", native_artifact="exe", optimize=optimize,
                          native_simd=enabled)
                    emitted = (output / "module.c").read_text()
                    # 24 integer comparisons, eight selections and one floating-point comparison.
                    self.assertEqual(emitted.count("vector_size(16)"), 33 if enabled else 0)
                    self.assertEqual(emitted.count("typedef float u_vector_"), int(enabled))
                    if optimize:
                        cache = json.loads((output / ".native-cache/build.json").read_text())
                        current = {unit["key"] for unit in cache["units"]}
                        self.assertTrue(current)
                        for unit in cache["units"]:
                            self.assertEqual(unit["reused"], enabled in keys)
                        self.assertEqual(keys.setdefault(enabled, current), current)
                    result = subprocess.check_output([output / host_target().program_name], timeout=30, text=True)
                    self.assertEqual(list(map(int, result.splitlines())), expected)

            self.assertTrue(keys[False].isdisjoint(keys[True]))


class MaskProbeTests(unittest.TestCase):
    def test_blend_must_be_inside_the_correct_specialization(self):
        from tools.checks.simd_native_probe.masks import check_codegen

        asm = """0000 <select_u8>:
  0: cmeq v0.16b, v0.16b, #0
  4: ret
0010 <select_i8>:
  10: cmeq v0.16b, v0.16b, #0
  14: bsl v0.16b, v1.16b, v2.16b
  18: ret
"""
        symbols = {("select", "u8"): "select_u8", ("select", "i8"): "select_i8"}
        with self.assertRaisesRegex(RuntimeError, r"vector code for select u8"):
            check_codegen(asm, symbols, "aarch64", True)
        fixed = asm.replace("  4: ret", "  4: bif v0.16b, v1.16b, v2.16b\n  8: ret")
        check_codegen(fixed, symbols, "aarch64", True)
        with self.assertRaisesRegex(RuntimeError, r"scalar code for select u8"):
            check_codegen(fixed, symbols, "aarch64", False)
        with self.assertRaisesRegex(RuntimeError, r"vector code for select u8"):
            check_codegen(fixed.replace("cmeq v0.16b, v0.16b, #0", "cmeq v0.8h, v0.8h, #0", 1),
                          symbols, "aarch64", True)
