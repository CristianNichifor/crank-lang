"""The first Direct Wasm SIMD implementation emits scalar instructions."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.frontend.modules import compile_path
from tools.profiling import wasm_instruction_profile as profile


class DirectSimdTests(unittest.TestCase):
    def generate(self, source, **options):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "main.crk"
            path.write_text(source, encoding="utf-8")
            _, checker, diagnostics, _ = compile_path(path)
            self.assertEqual(diagnostics, [])
            return DirectWasmBackend(checker, **options).generate()

    def test_explicit_vectors_use_only_scalar_instructions(self):
        binary, manifest = self.generate('''import "base:simd"
export extern "C" fn lane(x: i32) -> i32 {
    let a = simd.splat(i32, 4, x)
    let b = simd.from_array([4]i32{ 1, 2, 3, 4 })
    let c = simd.wrapping_add(a, b)
    let d = simd.replace(c, 1, x)
    if c == d { return 0 }
    let lanes = simd.to_array(d)
    return simd.extract(simd.from_array(lanes), 2)
}
fn main() {}
''')
        self.assertIn("lane", manifest)
        # Decode real instructions rather than scanning for a prefix byte that
        # can also appear in the immediate or data bytes of a scalar module.
        with patch.object(profile, "decode_simd", side_effect=AssertionError("unexpected SIMD instruction")):
            _, blocks, _ = profile.instrument(binary)
        self.assertTrue(blocks)

    def test_integer_opt_in_keeps_float_operations_scalar(self):
        for lane, count in (("f32", 4), ("f64", 2)):
            with self.subTest(lane=lane):
                source = f'''import "base:simd"
export extern "C" fn lane(x: {lane}) -> {lane} {{
    let a = simd.splat({lane}, {count}, x)
    let b = simd.replace(a, 1, 0.0)
    if a == b {{ return x }}
    return simd.extract(simd.from_array(simd.to_array(b)), 0)
}}
fn main() {{}}
'''
                self.assertEqual(self.generate(source), self.generate(source, experimental_v128=True))

    def test_unused_simd_import_keeps_the_scalar_module_identical(self):
        scalar = '''export extern "C" fn add(a: u32, b: u32) -> u32 {
    return int.wrapping_add(a, b)
}
fn main() {}
'''
        self.assertEqual(self.generate(scalar), self.generate(scalar, experimental_v128=True))
        self.assertEqual(self.generate(scalar),
                         self.generate('import "base:simd"\n' + scalar))


if __name__ == "__main__":
    unittest.main()
