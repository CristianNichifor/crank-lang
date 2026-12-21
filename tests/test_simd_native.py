"""Native integer SIMD emission, execution and object cache isolation."""
from itertools import product
from pathlib import Path
import json
import shutil
import subprocess
import tempfile
import unittest

from crank_lang.backends.c.backend import CBackend, build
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

    def test_add32_uses_unsigned_bits_without_widening_the_narrow_experiment(self):
        word, manifest = self.generate(experimental_add32=True)
        combined, original = self.generate(experimental_narrow_add=True, experimental_add32=True)
        self.assertEqual(manifest, original)
        self.assertEqual(word.count("vector_size(16)"), 2)
        self.assertEqual(combined.count("vector_size(16)"), 6)
        for source in (word, combined):
            self.assertEqual(source.count("typedef uni_u32 u_vector_"), 2)
            self.assertNotIn("typedef uni_u64 u_vector_", source)
        with self.assertRaisesRegex(ValueError, "must be a bool"):
            self.generate(experimental_add32=1)
        with self.assertRaisesRegex(ValueError, "uncached emission"):
            self.generate(experimental_add32=True, _function_emission_reuse=object())

    def test_add64_is_independent_and_requires_uncached_emission(self):
        wide, manifest = self.generate(experimental_add64=True)
        scalar, original = self.generate()
        self.assertEqual(manifest, original)
        self.assertEqual(wide.count("vector_size(16)"), 2)
        self.assertEqual(wide.count("typedef uni_u64 u_vector_"), 2)
        self.assertEqual(self.generate(experimental_add64=False), (scalar, original))
        with self.assertRaisesRegex(ValueError, "must be a bool"):
            self.generate(experimental_add64=1)
        with self.assertRaisesRegex(ValueError, "uncached emission"):
            self.generate(experimental_add64=True, _function_emission_reuse=object())

    def test_emission_reuse_cannot_mix_variants(self):
        with self.assertRaisesRegex(ValueError, "must be a bool"):
            self.generate(experimental_narrow_add="false")
        with self.assertRaisesRegex(ValueError, "uncached emission"):
            self.generate(experimental_narrow_add=True, _function_emission_reuse=object())

    def test_narrow_compare_requires_explicit_uncached_native_emission(self):
        with self.assertRaisesRegex(ValueError, "must be a bool"):
            self.generate(experimental_narrow_compare=1)
        with self.assertRaisesRegex(ValueError, "uncached emission"):
            self.generate(experimental_narrow_compare=True, _function_emission_reuse=object())
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(ValueError, "hosted native"):
                build(self.checker, folder, target="wasm", experimental_narrow_compare=True)
            self.assertFalse(list(Path(folder).iterdir()))

    def test_wide_comparison_is_independent_of_narrow_comparison(self):
        _, checker, diagnostics, _ = compile_path(FIXTURE / "compare.crk")
        self.assertEqual(diagnostics, [])
        scalar, original = CBackend(checker).generate()
        wide, manifest = CBackend(checker, experimental_wide_compare=True).generate()
        self.assertEqual(original, manifest)
        self.assertNotIn("vector_size(", scalar)
        for bits in (8, 16, 32, 64):
            for prefix in ("i", "u"):
                self.assertEqual(wide.count(f"typedef uni_{prefix}{bits} u_vector_"), 3 if bits >= 32 else 0)
        with self.assertRaisesRegex(ValueError, "must be a bool"):
            self.generate(experimental_wide_compare=1)
        with self.assertRaisesRegex(ValueError, "uncached emission"):
            self.generate(experimental_wide_compare=True, _function_emission_reuse=object())

    def test_build_rejects_other_targets_before_emission(self):
        with tempfile.TemporaryDirectory() as folder:
            for options in ({"target": "both"}, {"target": "wasm"}, {"target": "native", "emit": "c"},
                            {"target": "native", "profile": "freestanding"}):
                with self.subTest(options=options), self.assertRaisesRegex(ValueError, "hosted native"):
                    build(self.checker, folder, experimental_simd=True, **options)
                with self.subTest(options=options), self.assertRaisesRegex(ValueError, "hosted native"):
                    build(self.checker, folder, experimental_add32=True, **options)
                with self.subTest(options=options), self.assertRaisesRegex(ValueError, "hosted native"):
                    build(self.checker, folder, experimental_add64=True, **options)
                with self.subTest(options=options), self.assertRaisesRegex(ValueError, "hosted native"):
                    build(self.checker, folder, experimental_wide_compare=True, **options)
            with self.assertRaisesRegex(ValueError, "must be a bool"):
                build(self.checker, folder, target="native", experimental_simd="false")
            self.assertFalse(list(Path(folder).iterdir()))

    @unittest.skipUnless(shutil.which("clang") and (shutil.which("llvm-ar") or shutil.which("ar")),
                         "requires Clang and an archiver")
    def test_native_build_isolates_cache_and_executes_both_variants(self):
        self.check_variants(self.checker, "harness.c", {
            "experimental_simd": ("NARROW_ADD", 4),
            "experimental_add32": ("ADD32", 2),
            "experimental_add64": ("ADD64", 2),
        })

    @unittest.skipUnless(shutil.which("clang") and (shutil.which("llvm-ar") or shutil.which("ar")),
                         "requires Clang and an archiver")
    def test_native_comparisons_detect_each_bit_difference(self):
        _, checker, diagnostics, _ = compile_path(FIXTURE / "compare.crk")
        self.assertEqual(diagnostics, [])
        # No additions in this fixture. Even identical generated C must use
        # distinct object keys when the selected vector operations change.
        self.check_variants(checker, "compare.c", {
            "experimental_narrow_compare": ("NARROW_COMPARE", 12),
            "experimental_wide_compare": ("WIDE_COMPARE", 12),
            "experimental_add32": ("ADD32", 0),
        })

    @unittest.skipUnless(shutil.which("clang"), "requires Clang")
    def test_comparisons_fall_back_without_vector_reduction(self):
        _, checker, diagnostics, _ = compile_path(FIXTURE / "compare.crk")
        self.assertEqual(diagnostics, [])
        source, _ = CBackend(checker, profile="freestanding", experimental_narrow_compare=True,
                             experimental_wide_compare=True).generate()
        check = "__has_builtin(__builtin_reduce_and)"
        self.assertIn(check, source)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "compare.c"
            path.write_text(source)
            wasm = subprocess.check_output(["clang", "--target=wasm32", "-ffreestanding", "-E", "-P", path], timeout=30)
            self.assertNotIn(b"__builtin_reduce_and", wasm)
            self.assertNotIn(b"u_vector_", wasm)
            path.write_text(source.replace(check, "0"))
            plain = subprocess.check_output(["clang", "-E", "-P", path], timeout=30)
            self.assertNotIn(b"__builtin_reduce_and", plain)
            exe = Path(folder) / "probe.exe"
            subprocess.run(["clang", "-std=c11", path, FIXTURE / "compare.c", "-o", exe],
                           check=True, timeout=60)
            subprocess.run([exe], check=True, timeout=30)

    def test_simd_int_requires_bundled_specializations_and_uncached_emission(self):
        with self.assertRaisesRegex(ValueError, "must be a bool"):
            self.generate(experimental_simd_int=1)
        with self.assertRaisesRegex(ValueError, "uncached emission"):
            self.generate(experimental_simd_int=True, _function_emission_reuse=object())
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(ValueError, "hosted native"):
                build(self.checker, folder, target="wasm", experimental_simd_int=True)
            # Even a same-named generic in a same-named project module must
            # retain its own semantics.
            root = Path(folder)
            (root / "simd_int.crk").write_text('''import "base:simd"
pub fn wrapping_sub(comptime T: Type, comptime N: usize, a: simd.Vector(T, N), b: simd.Vector(T, N)) -> simd.Vector(T, N) {
    return b
}
''')
            (root / "main.crk").write_text('''import "base:simd"
import simd_int.{wrapping_sub}
fn main() {
    let a = simd.splat(u16, 8, 1)
    let b = simd.splat(u16, 8, 2)
    assert(wrapping_sub(a, b) == b)
}
''')
            _, checker, diagnostics, _ = compile_path(root / "main.crk")
            self.assertEqual(diagnostics, [])
            self.assertEqual(CBackend(checker, experimental_simd_int=True).generate(), CBackend(checker).generate())

    @unittest.skipUnless(shutil.which("clang") and (shutil.which("llvm-ar") or shutil.which("ar")),
                         "requires Clang and an archiver")
    def test_simd_int_oracles_cache_and_wasm_fallback(self):
        from tools.checks.simd_native_probe.arithmetic import fixture_for
        for op in ("sub", "mul"):
            with self.subTest(op=op), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                _, checker, diagnostics, _ = compile_path(fixture_for(root, op))
                self.assertEqual(diagnostics, [])
                self.check_variants(checker, "harness.c", {"experimental_simd_int": ("INT", 8)},
                                    flags=["-DPROBE_WRAPPING_" + op.upper()])
                source, _ = CBackend(checker, profile="freestanding", experimental_simd_int=True).generate()
                path = root / "probe.c"
                path.write_text(source)
                plain = subprocess.check_output(["clang", "--target=wasm32", "-ffreestanding", "-E", "-P", path],
                                                timeout=30)
                self.assertNotIn(b"u_vector_", plain)

    def check_variants(self, checker, harness, switches, *, flags=()):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            seen = {}
            modes = list(product((False, True), repeat=len(switches)))
            for enabled in modes * 2:
                options = dict(zip(switches, enabled)) if seen else {}
                operations = sum(count for flag, (_, count) in zip(enabled, switches.values()) if flag)
                _, manifest = build(checker, output, target="native", native_artifact="static",
                                    optimize=True, native_simd=False, **options)
                source = (output / "module.c").read_text()
                self.assertEqual(source.count("vector_size(16)"), operations)
                facts = json.loads((output / "build.json").read_text())
                for flag, (define, _) in zip(enabled, switches.values()):
                    self.assertEqual(f"-DUNI_EXPERIMENTAL_SIMD_{define}=1" in facts["compile"], flag)
                cache = json.loads((output / ".native-cache/build.json").read_text())
                unit, = cache["units"]
                self.assertEqual(unit["reused"], enabled in seen)
                if enabled in seen:
                    self.assertEqual(seen[enabled], (unit["key"], manifest))
                    continue
                seen[enabled] = unit["key"], manifest
                exe = output / "probe.exe"
                subprocess.run(["clang", *flags, FIXTURE / harness, output / "libmodule.a", "-o", exe],
                               check=True, timeout=60)
                result = subprocess.run([exe], capture_output=True, text=True, check=True, timeout=30)
                if harness == "harness.c":
                    self.assertIn("all wrapping results matched", result.stdout)
            self.assertEqual(len({key for key, _ in seen.values()}), len(modes))
            for _, manifest in seen.values():
                self.assertEqual(manifest, seen[modes[0]][1])

    @unittest.skipUnless(shutil.which("clang"), "requires Clang")
    def test_native_oracle_and_wasm_fallback(self):
        vector, _ = self.generate(experimental_narrow_add=True, experimental_add32=True, experimental_add64=True)
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "vector.c"
            source.write_text(vector, encoding="utf-8")
            exe = Path(folder) / "probe.exe"
            subprocess.run(["clang", "-O2", "-std=c11", source, FIXTURE / "harness.c", "-o", exe],
                           check=True, timeout=60)
            result = subprocess.run([exe], capture_output=True, text=True, check=True, timeout=30)
            self.assertIn("all wrapping results matched", result.stdout)
            wasm = subprocess.run(["clang", "--target=wasm32", "-ffreestanding", "-E", "-P", source],
                                  capture_output=True, check=True, timeout=30)
            self.assertNotIn(b"u_vector_", wasm.stdout)


class IntegerArithmeticProbeTests(unittest.TestCase):
    def test_packed_opcode_must_match_each_specialization_and_lane_width(self):
        from tools.checks.simd_native_probe.arithmetic import check_specializations

        asm = """0000 <signed_word>:
  00: psubd %xmm0, %xmm1
0008 <unsigned_word>:
  08: psubd %xmm0, %xmm1
"""
        symbols = {"i32": "signed_word", "u32": "unsigned_word"}
        check_specializations(asm, symbols, "x86_64", "sub", True)
        with self.assertRaisesRegex(RuntimeError, "Unexpected packed sub in i32"):
            check_specializations(asm, symbols, "x86_64", "sub", False)
        with self.assertRaisesRegex(RuntimeError, "Missing packed sub in u32"):
            check_specializations(asm.replace("08: psubd", "08: psubq"), symbols, "x86_64", "sub", True)

    def test_sse2_wide_multiply_requires_all_partial_products_in_each_body(self):
        from tools.checks.simd_native_probe.arithmetic import check_specializations

        product = "  00: pmuludq %xmm0, %xmm1\n"
        addition = "  04: paddq %xmm0, %xmm1\n"
        asm = "0000 <word>:\n" + product * 2 + "0010 <wide>:\n" + product * 3 + addition
        symbols = {"i32": "word", "u64": "wide"}
        check_specializations(asm, symbols, "x86_64", "mul", True)
        with self.assertRaisesRegex(RuntimeError, "2 packed products in word"):
            check_specializations(asm.replace(product, "", 1), symbols, "x86_64", "mul", True)
        with self.assertRaisesRegex(RuntimeError, "3 packed products in wide"):
            check_specializations(asm.replace(product * 3, product * 2), symbols, "x86_64", "mul", True)
        with self.assertRaisesRegex(RuntimeError, "cross-term addition in wide"):
            check_specializations(asm.replace("paddq", "paddd"), symbols, "x86_64", "mul", True)
        with self.assertRaisesRegex(RuntimeError, "Missing packed mul in i32"):
            check_specializations(asm.replace("pmuludq", "pmullq"), symbols, "x86_64", "mul", True)

    def test_arithmetic_timings_need_complete_paired_samples_and_oracle(self):
        from tools.checks.simd_native_probe.arithmetic import LANES, timings

        samples = "".join(f"timing add_{ty} 120 90\ntiming add_{ty} 140 70\n" for ty in LANES)
        output = samples + "scalar and opt-in wrapping results matched\n"
        result = timings(output, 2, 10)["shapes"]["u64"]
        self.assertEqual(result["scalar_median_ns_per_call"], 13)
        self.assertEqual(result["vector_median_ns_per_call"], 8)
        self.assertEqual(result["batch_ns_scalar_vector"], [[120, 90], [140, 70]])
        with self.assertRaisesRegex(RuntimeError, "completion marker"):
            timings(samples, 2, 10)
        with self.assertRaisesRegex(RuntimeError, "Expected 2 timing pairs for u64"):
            timings(output.replace("timing add_u64 120 90\n", ""), 2, 10)
        with self.assertRaisesRegex(RuntimeError, "Invalid timing"):
            timings(output.replace("120", "0"), 2, 10)

    @unittest.skipUnless(shutil.which("clang"), "requires Clang")
    def test_paired_timing_harness_runs_the_differential_oracle(self):
        from tools.checks.simd_native_probe.arithmetic import LANES, fixture_for, timings

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            _, checker, diagnostics, _ = compile_path(fixture_for(root, "mul"))
            self.assertEqual(diagnostics, [])
            sources = []
            for enabled in (False, True):
                source, _ = CBackend(checker, profile="freestanding", experimental_simd_int=enabled).generate()
                path = root / ("vector.c" if enabled else "scalar.c")
                rename = "".join(f"#define add_{ty} vector_add_{ty}\n" for ty in LANES)
                path.write_text((rename if enabled else "") + source)
                sources.append(path)
            exe = root / "probe.exe"
            subprocess.run(["clang", "-std=c11", "-DPROBE_WRAPPING_MUL", "-DPROBE_DIFFERENTIAL",
                            "-DPROBE_TIMING", "-DPROBE_PAIRS=2", "-DPROBE_CALLS=5000",
                            *sources, FIXTURE / "harness.c", "-o", exe], check=True, timeout=60)
            output = subprocess.check_output([exe], text=True, timeout=30)
            self.assertEqual(timings(output, 2, 5000)["shapes"].keys(), LANES.keys())

    def test_arm64_wide_multiply_checks_both_scalar_lanes(self):
        from tools.checks.simd_native_probe.arithmetic import check_specializations

        asm = """0000 <wide>:
  00: mul x1, x3, x1
  04: mul x0, x2, x0
  08: ret
"""
        symbols = {"u64": "wide"}
        report = check_specializations(asm, symbols, "aarch64", "mul", True)
        self.assertEqual(len(report["u64"]["scalar_fallback"]), 2)
        self.assertEqual(report["u64"]["packed"], [])
        with self.assertRaisesRegex(RuntimeError, "Expected two scalar multiplies in u64"):
            check_specializations(asm.replace("04: mul", "04: mov"), symbols, "aarch64", "mul", True)
        with self.assertRaisesRegex(RuntimeError, "Unexpected packed mul in u64"):
            check_specializations(asm.replace("08: ret", "08: mul v0.2s, v1.2s, v0.2s"),
                                  symbols, "aarch64", "mul", True)


class Arm64FloatProbeTests(unittest.TestCase):
    def test_packed_instructions_must_belong_to_the_right_specialization(self):
        from tools.checks.simd_native_probe.arm64 import check_float_ops

        def function(name, shape, *instructions):
            symbol = f"u_function_core_simd_float_{name}_{'a' if shape == '4s' else 'b'}"
            return f"0000 <{symbol}>:\n" + "".join(f"  00: deadbeef {op} v0.{width}, v1.{width}\n"
                                                  for op, width in instructions)

        asm = ""
        for shape in ("4s", "2d"):
            for name in ("add", "sub", "mul", "div"):
                asm += function(name, shape, ("f" + name, shape))
            asm += function("square_root", shape, ("fsqrt", shape))
            asm += function("abs", shape, ("and", "16b"))
            for name in ("select_less", "min", "max"):
                blends = [("bsl", "16b")] * (1 if name == "select_less" else 2)
                asm += function(name, shape, ("fcmgt", shape), *blends)
        check_float_ops(asm, True)
        with self.assertRaisesRegex(RuntimeError, "scalar build"):
            check_float_ops(asm, False)
        with self.assertRaisesRegex(RuntimeError, "lane width for square_root"):
            check_float_ops(asm.replace("fsqrt v0.2d", "fsqrt v0.4s"), True)
        with self.assertRaisesRegex(RuntimeError, "packed abs"):
            check_float_ops(asm.replace("and v0", "mov v0", 1), True)
        with self.assertRaisesRegex(RuntimeError, "blend count for max"):
            missing, _, suffix = asm.rpartition("bsl v0")
            check_float_ops(missing + "mov v0" + suffix + function("unused", "2d", ("bsl", "16b")), True)
