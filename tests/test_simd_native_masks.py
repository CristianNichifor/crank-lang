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
    # Distinct half masks expose duplicated or swapped blocks. Exercise every
    # bit as the only matching lane for both signed and unsigned comparisons.
    for ty, low, high in (("i8", -128, 127), ("u8", 0, 255)):
        lines.extend([f"    let base_{ty} = simd.splat({ty}, 32, {low})",
                      f"    let top_{ty} = simd.splat({ty}, 32, {high})",
                      "    for lane in 0..32 {",
                      f"        mut data = simd.to_array(base_{ty})",
                      f"        data[lane] = {high}",
                      "        let changed = simd.from_array(data)",
                      f"        print(simd_mask.equal(changed, top_{ty}).bits)",
                      f"        print(simd_mask.less(base_{ty}, changed).bits)",
                      f"        print(simd_mask.less_equal(top_{ty}, changed).bits)",
                      f"        print(simd_mask.count(simd_mask.equal(changed, top_{ty})))",
                      f"        print(simd_mask.count(simd_mask.equal(base_{ty}, changed)))",
                      "    }"])
        for i in range(32):
            expected.extend([1 << i] * 3 + [1, 31])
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
                    # Six wide byte comparisons add two 128-bit blocks each.
                    # Debug line reporting keeps the two source calls separate.
                    # Each fused count in optimized builds adds two blocks.
                    direct = 4 if enabled and optimize else 0
                    self.assertEqual(emitted.count("__builtin_reduce_add((("), direct)
                    self.assertEqual(emitted.count("vector_size(16)"), 45 * enabled + 2 * direct)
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
    @unittest.skipUnless(shutil.which("clang"), "Clang unavailable")
    def test_byte_packing_is_selected_by_target(self):
        from tools.checks.simd_native_probe.masks import emit, fixture_for

        with tempfile.TemporaryDirectory() as work:
            _, checker, diagnostics, _ = compile_path(fixture_for(Path(work)))
            self.assertEqual(diagnostics, [])
            code, _ = emit(checker, True)
        # Three comparisons each for i8 and u8. Big-endian NEON must keep
        # lane-by-lane packing, and Wasm must retain the original Crank body.
        for target, counts in (("x86_64-linux-gnu", (6, 0, 0)),
                               ("aarch64-linux-gnu", (0, 6, 0)),
                               ("aarch64_be-linux-gnu", (0, 0, 6)),
                               ("wasm32", (0, 0, 0))):
            with self.subTest(target=target):
                clang = ["clang", "--target=" + target, "-ffreestanding", "-std=c11", "-x", "c", "-"]
                source = subprocess.check_output([*clang, "-E", "-P"], text=True, input=code, timeout=30)
                self.assertEqual(tuple(source.count(marker) for marker in
                                       ("__builtin_ia32_pmovmskb128(", "__builtin_reduce_add(", " & 1u) << 15)")),
                                 counts)
                subprocess.run([*clang, "-fsyntax-only", "-Werror"], text=True, input=code, check=True, timeout=30)

                if counts[0] or counts[1]:
                    # Simulate the same CPU features with a compiler lacking the intrinsic.
                    missing = "ia32_pmovmskb128" if counts[0] else "reduce_add"
                    fallback = code.replace(f"__builtin_{missing}", "__builtin_missing_byte_pack")
                    plain = subprocess.check_output([*clang, "-E", "-P"], text=True, input=fallback, timeout=30)
                    self.assertNotIn("__builtin_missing_byte_pack", plain)
                    self.assertEqual(plain.count(" & 1u) << 15)"), 6)
                    subprocess.run([*clang, "-fsyntax-only", "-Werror"], text=True, input=fallback,
                                   check=True, timeout=30)

    def test_byte_comparisons_require_packed_extraction(self):
        from tools.checks.simd_native_probe.masks import check_codegen

        for arch, compare, pack in (("x86_64", "pcmpeqb %xmm1, %xmm0", "pmovmskb %xmm0, %eax"),
                                    ("aarch64", "cmeq v0.16b, v0.16b, v1.16b", "addv h0, v0.8h")):
            with self.subTest(arch=arch):
                symbols = {("equal", "u8"): "equal_u8"}
                asm = f"0000 <equal_u8>:\n  0: {compare}\n  4: ret\n"
                with self.assertRaisesRegex(RuntimeError, r"vector code for equal u8"):
                    check_codegen(asm, symbols, arch, True)
                with self.assertRaisesRegex(RuntimeError, r"scalar code for equal u8"):
                    check_codegen(asm, symbols, arch, False)
                check_codegen(asm.replace("  4: ret", f"  4: {pack}\n  8: ret"), symbols, arch, True)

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
