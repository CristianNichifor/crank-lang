"""Differential checks for opt-in floating-point blends and pairwise sums."""
from pathlib import Path
import platform
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.backend import build
from crank_lang.backends.c.native_build import host_target
from crank_lang.frontend.modules import compile_path


FLOATS = """import "base:simd"
import "core:simd_mask"
import "core:simd_float"

type Narrow = simd.Vector(f32, 4)
type Wide = simd.Vector(f64, 2)

fn main() {
    let a = simd.from_array([4]f32 {
        f32_from_bits(0xff800031), 0.0, f32_from_bits(0x80000000), f32_from_bits(0x7fc0002a)
    })
    let b = simd.from_array([4]f32 {
        1.0, f32_from_bits(0x80000000), 0.0, f32_from_bits(0xff800020)
    })
    for i in 0..16 {
        let mask = simd_mask.Mask(Narrow) { bits: 0xfffffff0 | (i as u32) }
        let lanes = simd.to_array(simd_mask.select(mask, a, b))
        for j in 0..4 { print(f32_to_bits(lanes[j])) }
    }
    let z = f64_from_bits(0x8000000000000000)
    let x = simd.from_array([2]f64 { f64_from_bits(0x7ff0000000000031), z })
    let y = simd.from_array([2]f64 { f64_from_bits(0xfff800000000002a), 0.0 })
    for i in 0..4 {
        let mask = simd_mask.Mask(Wide) { bits: 0xfffffffc | (i as u32) }
        let lanes = simd.to_array(simd_mask.select(mask, x, y))
        for j in 0..2 { print(f64_to_bits(lanes[j])) }
    }
    let cancel = simd.from_array([4]f32 { 1e30, 1.0, -1e30, 1.0 })
    print(f32_to_bits(simd_float.reduce_add(cancel)))
    print(f32_to_bits(simd_float.reduce_add(simd.splat(f32, 4, f32_from_bits(0x80000000)))))
    print(f64_to_bits(simd_float.reduce_add(simd.splat(f64, 2, z))))
    print(f64_to_bits(simd_float.reduce_min(y)) & 0x7ff8000000000000)
}
"""


TRAP = """import "base:simd"
import "core:simd_mask"
import "core:simd_float"

type Narrow = simd.Vector(f32, 4)

fn read(values: []f32, i: usize) -> f32 {
    let all = simd_mask.Mask(Narrow) { bits: 15 }
    let a = simd.splat(f32, 4, 1.0)
    let lanes = simd_mask.select(all, a, simd.splat(f32, 4, values[i]))
    return simd_float.reduce_add(lanes)
}

fn main() {
    let values = [1]f32 { 1.0 }
    print(read(values, 1))
}
"""


@unittest.skipUnless(shutil.which("clang") and platform.machine().lower() in
                     {"amd64", "x86_64", "aarch64", "arm64"}, "requires x86-64 or AArch64 Clang")
class NativeFloatTests(unittest.TestCase):
    def compare_modes(self, program, check):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "main.crk"
            path.write_text(program)
            _, checker, diagnostics, _ = compile_path(path)
            self.assertEqual(diagnostics, [])
            output = Path(folder) / "compiled"
            for optimize in (False, True):
                for enabled in (False, True):
                    with self.subTest(native_simd=enabled, optimize=optimize):
                        build(checker, output, target="native", native_artifact="exe", optimize=optimize,
                              native_simd=enabled)
                        emitted = (output / "module.c").read_text()
                        self.assertEqual("__builtin_shufflevector" in emitted, enabled)
                        result = subprocess.run([output / host_target().program_name], timeout=30,
                                                capture_output=True, text=True)
                        check(emitted, result, enabled, optimize)

    def test_float_mask_bits_pair_order_and_scalar_reductions(self):
        expected = []
        for left, right in (
            ([0xff800031, 0, 0x80000000, 0x7fc0002a], [0x3f800000, 0x80000000, 0, 0xff800020]),
            ([0x7ff0000000000031, 0x8000000000000000], [0xfff800000000002a, 0]),
        ):
            for mask in range(1 << len(left)):
                expected.extend(a if mask & (1 << lane) else b for lane, (a, b) in enumerate(zip(left, right)))
        expected.extend([0, 0x80000000, 0x8000000000000000, 0x7ff8000000000000])

        def check(emitted, result, enabled, optimize):
            # Two unsigned blends and one f32 pair sum. Wide and min reductions stay scalar.
            self.assertEqual(emitted.count("vector_size(16)"), 3 if enabled else 0)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(list(map(int, result.stdout.splitlines())), expected)

        self.compare_modes(FLOATS, check)

    def test_unselected_argument_still_traps(self):
        def check(emitted, result, enabled, optimize):
            codes = (0xC000001D, 0x80000003) if sys.platform == "win32" else (-signal.SIGILL, -signal.SIGTRAP)
            self.assertIn(result.returncode, codes, result.stderr)
            self.assertEqual(result.stdout, "")
            if not optimize:
                self.assertIn("error[R004]: Index 1 is outside", result.stderr)

        self.compare_modes(TRAP, check)
