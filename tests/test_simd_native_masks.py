"""Cross-check native mask packing against scalar Crank and Python lane comparisons."""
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
            for enabled, optimize in ((False, True), (True, False), (True, True)):
                with self.subTest(native_simd=enabled, optimize=optimize):
                    build(checker, output, target="native", native_artifact="exe", optimize=optimize,
                          native_simd=enabled)
                    emitted = (output / "module.c").read_text()
                    # 24 integer specializations and one floating-point comparison.
                    self.assertEqual(emitted.count("vector_size(16)"), 25 if enabled else 0)
                    self.assertEqual(emitted.count("typedef float u_vector_"), int(enabled))
                    result = subprocess.check_output([output / host_target().program_name], timeout=30, text=True)
                    self.assertEqual(list(map(int, result.splitlines())), expected)
