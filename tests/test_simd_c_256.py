"""Portable 256-bit vectors use two 128-bit native blocks or the full scalar path."""
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

from crank_lang.backends.c.backend import CBackend
from crank_lang.frontend.modules import compile_path


WIDE = '''import "base:simd"
import "core:simd_int"
import "core:simd_float"
import "core:simd_mask"

fn main() {
    let a = simd.splat(u8, 32, 0)
    let b = simd.replace(a, 31, 255)
    let c = simd.wrapping_add(b, b)
    assert(a != c)
    assert(b == b)
    let mask = simd_mask.less(a, b)
    assert_equal(mask.bits, 0x80000000)
    assert_equal(simd.extract(simd_mask.select(mask, b, a), 31), 255)
    assert_equal(simd.extract(simd_int.wrapping_mul(b, b), 31), 1)
    assert_equal(simd.extract(simd_int.saturating_add(b, b), 31), 255)

    let x = simd.splat(f32, 8, 1.0)
    let y = simd.replace(x, 7, 3.0)
    assert(x != y)
    assert_equal(simd_float.reduce_add(simd_float.add(x, y)), 18.0)
    assert_equal(simd_float.reduce_max(simd_float.min(x, y)), 1.0)
    let z = simd.splat(f64, 4, 1.0)
    let w = simd.replace(z, 3, 5.0)
    assert_equal(simd_float.reduce_mul(simd_float.max(z, w)), 5.0)
}
'''


class WideCEmission(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as folder:
            entry = Path(folder) / "main.crk"
            entry.write_text(WIDE, encoding="utf-8")
            _, checker, diagnostics, _ = compile_path(entry)
            if diagnostics:
                raise AssertionError(diagnostics)
            cls.scalar, cls.manifest = CBackend(checker).generate()
            backend = CBackend(checker, experimental_narrow_add=True, experimental_narrow_compare=True,
                               experimental_simd_int=True)
            backend._native_simd = True
            cls.packed, cls.packed_manifest = backend.generate()

    def test_both_target_layouts_keep_16_byte_alignment(self):
        for code in (self.scalar, self.packed):
            vectors = re.findall(r" f_lanes; } (\w+);", code)
            self.assertEqual(len(vectors), 3)
            for name in vectors:
                assertion = f"sizeof({name}) == 32 && _Alignof({name}) == 16"
                self.assertEqual(code.count(assertion), 2)

    def test_packed_equality_reduces_both_blocks(self):
        tests = [line for line in self.packed.splitlines() if " = __builtin_reduce_and(" in line]
        self.assertEqual(len(tests), 3)
        self.assertTrue(all(line.count("__builtin_reduce_and(") == 2 for line in tests))
        self.assertEqual(sum(" && " in line for line in tests), 1)
        self.assertEqual(sum(" || " in line for line in tests), 2)
        self.assertEqual(self.packed_manifest, self.manifest)

    def test_masks_and_vector_results_include_the_upper_block(self):
        self.assertNotIn("vector_size(32)", self.packed)
        self.assertIn("ext_vector_type(4)", self.packed)
        self.assertIn("ext_vector_type(2)", self.packed)
        self.assertNotRegex(self.packed, r"typedef float .*ext_vector_type\(8\)")
        # Only the two byte comparisons shuffle, never the wide float reduction.
        shuffles = [line for line in self.packed.splitlines() if "__builtin_shufflevector(" in line]
        self.assertEqual(len(shuffles), 2)
        for line in shuffles:
            self.assertIn("0, 8, 1, 9, 2, 10, 3, 11, 4, 12, 5, 13, 6, 14, 7, 15", line)
        self.assertEqual(self.packed.count("(uni_u32)__builtin_ia32_pmovmskb128("), 2)
        self.assertEqual(self.packed.count(" = __builtin_reduce_add("), 2)
        self.assertEqual(self.packed.count(" & 1u) << 15)"), 2)
        self.assertRegex(self.packed, r"\.f_bits=u_bits_\d+ \| \(u_bits_\d+ << 16\)")
        self.assertIn(".f_bits >> 24)", self.packed)
        writes = re.findall(r"__builtin_memcpy\(&\w+\.f_lanes\.data\[(\d+)\], &u_left_", self.packed)
        self.assertEqual(writes.count("16"), 4)
        self.assertEqual(writes.count("4"), 2)
        self.assertEqual(writes.count("2"), 1)

    def test_scalar_fallback_reaches_lane_31(self):
        self.assertNotIn("vector_size(", self.scalar)
        self.assertNotIn("ext_vector_type(", self.scalar)
        self.assertRegex(self.scalar, r"\.f_lanes\.data\[31\] == \w+\.f_lanes\.data\[31\]")
        self.assertRegex(self.scalar, r"\.f_lanes\.data\[31\] \+ .*\.f_lanes\.data\[31\]")

    @unittest.skipUnless(shutil.which("clang"), "Clang unavailable")
    def test_clang_accepts_native_and_wasm_branches(self):
        for flags in ([], ["--target=wasm32", "-ffreestanding"]):
            with self.subTest(flags=flags):
                proc = subprocess.run(["clang", "-std=c11", "-fsyntax-only", "-w", *flags, "-x", "c", "-"],
                                      input=self.packed, text=True, capture_output=True, timeout=30)
                self.assertEqual(proc.returncode, 0, proc.stderr)
