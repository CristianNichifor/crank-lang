"""Kernel slice K0: native freestanding objects and the no-trap rule."""
import ctypes
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from crank_lang.backends.c.native_build import COFF, MACHO, host_target
from native_fixture import temporary_library
from tools.checks import kernel_k0_checks

ROOT = Path(__file__).resolve().parents[1]
MIX = ROOT / "examples" / "freestanding-mix-checksum.crk"
SHIFTING = ROOT / "examples" / "freestanding-kernel.crk"


# Builtins the C backend may name without a guard: GCC 13 documents each, or it is the __builtin_ form of a C function.
# A trailing part such as ll or a width is added where the C is emitted.
GCC_BUILTINS = frozenset("""add_overflow alloca_with_align bswap clz clzll constant_p ctz ctzll frame_address memchr memcpy memmove memset
    mul_overflow offsetof popcount popcountll sqrt sqrtf sub_overflow trap trunc unreachable""".split())
# Named only behind __has_builtin, __clang__ or __wasm__.
GUARDED_BUILTINS = frozenset("""assume ia32_psadbw128 ia32_pmovmskb128 elementwise_add_sat elementwise_sub_sat elementwise_sqrt
                               reduce_add reduce_and rotate
    shufflevector wasm_memory_grow wasm_memory_size""".split())


# One of the four functions that docs/reference/freestanding.md leaves to the embedder. ELF finds it in the C library
# of the test process; a Windows link has to have it.
MEMCMP = """int memcmp(const void *left, const void *right, __SIZE_TYPE__ size) {
    const unsigned char *a = left, *b = right;
    for (__SIZE_TYPE__ i = 0; i < size; i++) if (a[i] != b[i]) return a[i] < b[i] ? -1 : 1;
    return 0;
}
"""


def build(source, output, *extra, target="native"):
    backend = ("--wasm-backend", "direct") if target == "wasm" else ()
    return subprocess.run([sys.executable, str(ROOT / "crank"), "build", str(source), "-o", str(output),
                           "--target", target, *backend, "--profile", "freestanding", *extra],
                          capture_output=True, text=True, timeout=120)


def kernel_checksum(seed, count):
    mask, word = (1 << 24) - 1, (1 << 32) - 1
    remaining = min(count, 1048576)
    sample = ((seed ^ (seed >> 24)) & mask) | 1
    digest = seed
    while remaining > 0:
        sample = (sample ^ ((sample << 7) & word)) & mask
        sample ^= sample >> 9
        sample = (sample ^ ((sample << 8) & word)) & mask
        digest = ((digest >> 3) | (((digest & 7) << 29) & word)) ^ sample ^ remaining
        remaining -= 1
    return digest


def mix_checksum(seed, rounds):
    mask = (1 << 64) - 1
    state = seed ^ 1469598103934665603
    for i in range(rounds):
        state = ((state ^ (i & 255)) * 1099511628211) & mask
        state ^= state >> 29
    return state


RANGE_LOOPS = """module demo.ok

fn sum_all(v: []u8) -> u32 {
    mut total: u32 = 0
    for i in 0..v.len {
        total = total ^ (v[i] as u32)
    }
    return total
}

export extern "C" fn count_letters() -> u32 {
    mut n: u32 = 0
    for c in 'a'..'z' {
        n = n ^ 1
    }
    return n
}

export extern "C" fn negative_start() -> i32 {
    mut n: i32 = 0
    for i in (-3 as i32)..4 {
        n = n ^ 1
    }
    return n
}

export extern "C" fn at_max(m: u8) -> u32 {
    mut n: u32 = 0
    for i in m..255 {
        n = n ^ 1
    }
    return n
}

export extern "C" fn at_max_i32(m: i32) -> u32 {
    mut n: u32 = 0
    for i in m..2147483647 {
        n = n ^ 1
    }
    return n
}

export extern "C" fn nested(a: usize, b: usize) -> u32 {
    mut n: u32 = 0
    outer: for i in 0..a {
        for j in 0..b {
            if j == 3 { continue outer }
            if i == 7 { break outer }
            n = n ^ 1
        }
    }
    return n
}

export extern "C" fn reversed(a: usize) -> u32 {
    mut n: u32 = 0
    for i in a..0 { n = n ^ 1 }
    for i in 5..5 { n = n ^ 1 }
    return n
}

export extern "C" fn checksum() -> u32 {
    let a = [4]u8 { 1, 2, 3, 4 }
    return sum_all(a)
}
"""

RANGE_LOOP_REJECTS = {
    "an addition in the body": ("""module demo.bad
export extern "C" fn f(a: usize) -> usize {
    mut n: usize = 0
    for i in 0..a {
        n = i + 1
    }
    return n
}
""", "case.crk:5:15: error[E720]: checked usize add"),
    "an end that can trap": ("""module demo.bad
export extern "C" fn f(a: usize, b: usize) -> usize {
    mut n: usize = 0
    for i in 0..a + b {
        n = n ^ 1
    }
    return n
}
""", "case.crk:4:19: error[E720]: checked usize add"),
    "an index into another slice": ("""module demo.bad
fn f(v: []u8, w: []u8) -> u8 {
    mut n: u8 = 0
    for i in 0..v.len {
        n = n ^ w[i]
    }
    return n
}
export extern "C" fn g() -> u8 {
    let a = [2]u8 { 1, 2 }
    return f(a, a)
}
""", "case.crk:5:18: error[E720]: index"),
}


class ReproducibleEmissionTests(unittest.TestCase):
    def check(self, emit_c=kernel_k0_checks.emit_c):
        fixtures = [MIX, SHIFTING]
        with patch.object(kernel_k0_checks, "corpus", return_value=fixtures), \
                patch.object(kernel_k0_checks, "emit_c", emit_c):
            return kernel_k0_checks.reproducible(SimpleNamespace(jobs=2))

    def test_the_same_c_from_two_checkouts_passes(self):
        summary, passed = self.check()
        self.assertTrue(passed, summary)
        self.assertEqual(summary, {"fixtures": 2, "differing": [], "skipped": []})

    def test_directory_import_through_a_tracked_symlink_is_compared(self):
        graph = ROOT / "tests/pass/graph-analyzer.crk"
        with patch.object(kernel_k0_checks, "corpus", return_value=[graph]):
            summary, passed = kernel_k0_checks.reproducible(SimpleNamespace(jobs=2))
        self.assertTrue(passed, summary)
        self.assertEqual(summary, {"fixtures": 1, "differing": [], "skipped": []})

    def test_a_checkout_path_in_the_c_fails(self):
        def leak_path(root, source, output):
            output.mkdir(parents=True)
            (output / "module.c").write_text(str(source))
            return SimpleNamespace(returncode=0)

        summary, passed = self.check(leak_path)
        self.assertFalse(passed)
        self.assertEqual(len(summary["differing"]), 2)

    def test_no_compared_fixture_fails(self):
        summary, passed = self.check(lambda *_: SimpleNamespace(returncode=1))
        self.assertFalse(passed)
        self.assertEqual(len(summary["skipped"]), 2)


def darwin_test_library_options():
    # The kernel object must have no undefined symbols. The ctypes harness
    # itself is hosted, and dyld requires a load command even for a dylib
    # with no imported symbols. Give only this link the SDK's libSystem.
    from crank_lang.backends.c.native_build import macos_sdk
    return ["-dynamiclib", "-isysroot", str(macos_sdk()), "-Wl,-undefined,error", "-lSystem"]


def freestanding_library(output, embedder=None):
    """The object as a library, linked with the C source of what its embedder provides."""
    options = darwin_test_library_options() if sys.platform == "darwin" else ["-shared"]
    if host_target() == COFF:
        exports = json.loads((output / "module.json").read_text())
        options += [*COFF.link_options(), "-Wl,/noentry,/noimplib",
                    *(f"-Wl,/export:{entry['symbol']}" for entry in exports.values())]
    library = output / "module.so"
    if embedder is not None:
        (output / "embedder.c").write_text(embedder)
        # Without builtins, or Clang may turn the loop of a memcmp into a call of memcmp.
        options = ["-O1", "-ffreestanding", "-fno-builtin", output / "embedder.c", *options]
    subprocess.run(["clang", "-nostdlib", output / "module.o", *options, "-o", library],
                   check=True, timeout=60)
    return temporary_library(library)


class NativeFreestandingTests(unittest.TestCase):
    @unittest.skipUnless(all(shutil.which(tool) for tool in ("clang", "ld64.lld", "llvm-objdump")),
                         "Mach-O cross-linker and inspector required")
    def test_darwin_harness_loads_libsystem_even_without_imports(self):
        with tempfile.TemporaryDirectory() as folder:
            sdk = Path(folder) / "Test SDK"
            stub = sdk / "usr/lib/libSystem.tbd"
            stub.parent.mkdir(parents=True)
            stub.write_text("""--- !tapi-tbd
tbd-version: 4
targets: [ arm64-macos, x86_64-macos ]
install-name: '/usr/lib/libSystem.B.dylib'
...
""")
            dest = Path(folder) / "module.so"
            with patch("crank_lang.backends.c.native_build.macos_sdk", return_value=sdk):
                options = darwin_test_library_options()
            for arch in ("arm64", "x86_64"):
                with self.subTest(arch=arch):
                    subprocess.run(["clang", f"--target={arch}-apple-macos11", "-fuse-ld=lld",
                                    "-nostdlib", "-x", "c", "-", *options, "-o", dest],
                                   input="int kernel(void) { return 7; }", text=True, check=True, timeout=60)
                    deps = subprocess.run(["llvm-objdump", "--macho", "--dylibs-used", dest],
                                          capture_output=True, text=True, check=True, timeout=60)
                    self.assertIn("/usr/lib/libSystem.B.dylib", deps.stdout)

    def test_integer_matrix(self):
        from test_kernel_k0_integers import matrix
        source, cases = matrix()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        output = Path(folder.name).resolve()
        path = output / "case.crk"
        path.write_text(source)
        result = build(path, output, "--no-trap")
        self.assertEqual(result.returncode, 0, result.stderr)
        evidence = json.loads((output / "module.freestanding.json").read_text())
        self.assertEqual(evidence["trap_instructions"], 0)
        self.assertEqual(evidence["undefined_symbols"], [])
        with freestanding_library(output) as lib:
            for name, ctype, x, expected in cases:
                f = getattr(lib, name)
                f.argtypes, f.restype = [ctype], ctype
                self.assertEqual(f(x), expected, (name, x))

    def test_guarded_slice_native(self):
        from test_kernel_k0_integers import COMBINE_CASES, GUARDED_SLICE, SLICE_CASES
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            path = output / "guarded.crk"
            path.write_text(GUARDED_SLICE)
            result = build(path, output, "--no-trap")
            self.assertEqual(result.returncode, 0, result.stderr)
            evidence = json.loads((output / "module.freestanding.json").read_text())
            self.assertEqual(evidence["trap_instructions"], 0)
            self.assertEqual(evidence["undefined_symbols"], [])
            with freestanding_library(output) as lib:
                data = (ctypes.c_uint8 * 5)(11, 12, 13, 14, 15)
                for name, length, x, expected in SLICE_CASES:
                    f = getattr(lib, name)
                    f.argtypes = [ctypes.POINTER(ctypes.c_uint8), ctypes.c_size_t, ctypes.c_int32]
                    f.restype = ctypes.c_uint8
                    self.assertEqual(f(data, length, x), expected, (name, length, x))
                keys = (ctypes.c_uint8 * 5)(0, 1, 0, 1, 0)
                table = (ctypes.c_uint8 * 6)(99, 8, 99, 15, 99, 99)
                lib.combine.argtypes = [ctypes.POINTER(ctypes.c_uint8), ctypes.c_size_t] * 3
                lib.combine.restype = ctypes.c_uint8
                for a, b, c, expected in COMBINE_CASES:
                    self.assertEqual(lib.combine(data, a, keys, b, table, c), expected, (a, b, c))

    def test_byte_slices_compare_without_a_header(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            (output / "same.crk").write_text('export extern "C" fn same(xs: []u8, ys: []u8) -> bool { return xs == ys }\n')
            result = build(output / "same.crk", output)
            self.assertEqual(result.returncode, 0, result.stderr)
            evidence = json.loads((output / "module.freestanding.json").read_text())
            prefix = "_" if host_target() == MACHO else ""
            self.assertEqual(evidence["allowed_environment_symbols"],
                             [prefix + name for name in ("memcmp", "memcpy", "memmove", "memset")])
            self.assertLessEqual(set(evidence["undefined_symbols"]), {prefix + "memcmp"})
            with freestanding_library(output, MEMCMP) as lib:
                lib.same.argtypes = [ctypes.c_char_p, ctypes.c_size_t] * 2
                lib.same.restype = ctypes.c_bool
                long = b"longer than two words"
                for x, y in ((b"", b""), (b"abc", b"abc"), (b"abc", b"abd"), (long, long), (long, long[:-1] + b"z"), (long, long[:-1])):
                    self.assertEqual(lib.same(x, len(x), y, len(y)), x == y, (x, y))

    def test_range_loop_step_is_proven_on_every_no_trap_target(self):
        expected = [4, 1, 1, 1, 0, 1, 1, 0]
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "case.crk"
            source.write_text(RANGE_LOOPS)
            native = Path(directory) / "native"
            result = build(source, native, "--no-trap")
            self.assertEqual(result.returncode, 0, result.stderr)
            evidence = json.loads((native / "module.freestanding.json").read_text())
            self.assertEqual(evidence["trap_instructions"], 0)
            self.assertEqual(evidence["undefined_symbols"], [])
            with freestanding_library(native) as lib:
                lib.at_max.argtypes, lib.at_max_i32.argtypes = [ctypes.c_uint8], [ctypes.c_int32]
                lib.nested.argtypes, lib.reversed.argtypes = [ctypes.c_size_t] * 2, [ctypes.c_size_t]
                lib.negative_start.restype = ctypes.c_int32
                for name in ("checksum", "count_letters", "at_max", "at_max_i32", "nested", "reversed"):
                    getattr(lib, name).restype = ctypes.c_uint32
                got = [lib.checksum(), lib.count_letters(), lib.negative_start(), lib.at_max(250),
                       lib.at_max(255), lib.at_max_i32(2147483640), lib.nested(10, 5), lib.reversed(3)]
                self.assertEqual(got, expected)
            for name, extra in (("direct", ("--wasm-backend", "direct")), ("clang", ())):
                wasm = Path(directory) / name
                run = subprocess.run([sys.executable, str(ROOT / "crank"), "build", str(source), "-o", str(wasm),
                                      "--target", "wasm", "--profile", "freestanding", "--no-trap", *extra],
                                     capture_output=True, text=True, timeout=120)
                self.assertEqual(run.returncode, 0, run.stderr)
                if shutil.which("node") is None:
                    continue
                script = ("import fs from 'fs';"
                          "const m=await WebAssembly.instantiate(fs.readFileSync(process.argv[2]),{});"
                          "const e=m.instance.exports;console.log(JSON.stringify([e.checksum(),e.count_letters(),"
                          "e.negative_start(),e.at_max(250),e.at_max(255),e.at_max_i32(2147483640),"
                          "e.nested(10n,5n),e.reversed(3n)].map(Number)))")
                (wasm / "run.mjs").write_text(script)
                node = subprocess.run(["node", str(wasm / "run.mjs"), str(wasm / "module.wasm")],
                                      capture_output=True, text=True, timeout=60)
                self.assertEqual(node.returncode, 0, node.stderr)
                self.assertEqual(json.loads(node.stdout), expected)

    def test_range_loop_proof_covers_only_the_step(self):
        for reason, (text, message) in RANGE_LOOP_REJECTS.items():
            for target in ("native", "wasm"):
                with self.subTest(reason=reason, target=target), tempfile.TemporaryDirectory() as directory:
                    source = Path(directory) / "case.crk"
                    source.write_text(text)
                    result = build(source, Path(directory) / "out", "--no-trap", target=target)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn(message, result.stderr)

    def test_no_trap_object_has_no_libc_symbol_and_no_trap(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            result = build(MIX, output, "--no-trap", "--release")
            self.assertEqual(result.returncode, 0, result.stderr)
            evidence = json.loads((output / "module.freestanding.json").read_text())
            self.assertEqual(evidence["undefined_symbols"], [])
            self.assertEqual(evidence["trap_instructions"], 0)
            self.assertTrue(evidence["no_trap"])
            nm = "llvm-nm" if host_target() == COFF else "nm"
            undefined = subprocess.run([nm, "-u", str(output / "module.o")], check=True,
                                       capture_output=True, text=True).stdout
            self.assertEqual(undefined.strip(), "")
            with freestanding_library(output) as lib:
                function = lib.mix_checksum
                function.argtypes, function.restype = [ctypes.c_uint64] * 2, ctypes.c_uint64
                for seed, rounds in [(0, 0), (7, 1000), (2**64 - 1, 300)]:
                    self.assertEqual(function(seed, rounds), mix_checksum(seed, rounds))

    def test_trapping_build_keeps_checks(self):
        with tempfile.TemporaryDirectory() as directory:
            result = build(SHIFTING, Path(directory))
            self.assertEqual(result.returncode, 0, result.stderr)
            evidence = json.loads((Path(directory) / "module.freestanding.json").read_text())
            self.assertEqual(evidence["undefined_symbols"], [])

    def test_wrapping_shift_kernel_builds_without_traps(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            result = build(SHIFTING, output, "--no-trap")
            self.assertEqual(result.returncode, 0, result.stderr)
            evidence = json.loads((output / "module.freestanding.json").read_text())
            self.assertEqual((evidence["undefined_symbols"], evidence["trap_instructions"]), ([], 0))
            with freestanding_library(output) as lib:
                function = lib.checksum
                function.argtypes, function.restype = [ctypes.c_uint32] * 2, ctypes.c_uint32
                self.assertEqual(kernel_checksum(0, 1), 33152)
                for seed, count in [(0, 1), (7, 1000), (2**32 - 1, 300), (12345, 2**32 - 1)]:
                    self.assertEqual(function(seed, count), kernel_checksum(seed, count))

    def test_direct_wasm_no_trap_leaves_no_executable_trap(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            result = build(SHIFTING, output, "--no-trap", target="wasm")
            self.assertEqual(result.returncode, 0, result.stderr)
            evidence = json.loads((output / "module.no-trap.json").read_text())
            self.assertEqual(evidence["unreachable_instructions"], 0)
            self.assertEqual(evidence["integer_division_instructions"], 0)

    def test_hosted_no_trap_wasm_counts_vectors_and_indirect_calls(self):
        cases = {"vector": """import "base:simd"
export extern "C" fn answer(x: i32) -> i32 { return simd.extract(simd.splat(i32, 4, x), 3) }
""", "trait": """trait Get { fn get(self: ref Self) -> i32 }
type Held { x: i32 }
impl Get for Held { fn get(self: ref Held) -> i32 { return self.x } }
fn through(value: ref dyn Get) -> i32 { return Get.get(value) }
export extern "C" fn answer(x: i32) -> i32 { let held = Held { x } return through(dyn(Get, ref held)) }
"""}
        for name, text in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                output = Path(directory)
                (output / "case.crk").write_text(text)
                result = subprocess.run([sys.executable, str(ROOT / "crank"), "build", str(output / "case.crk"), "-o", directory,
                                         "--target", "wasm", "--wasm-backend", "direct", "--no-trap"],
                                        capture_output=True, text=True, timeout=120)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads((output / "module.no-trap.json").read_text())["integer_division_instructions"], 0)
                if shutil.which("node"):
                    script = ("WebAssembly.instantiate(require('fs').readFileSync(process.argv[1]))"
                              ".then(({instance}) => console.log(instance.exports.answer(-7)))")
                    run = subprocess.run(["node", "-e", script, str(output / "module.wasm")], capture_output=True, text=True, timeout=60)
                    self.assertEqual(run.stdout, "-7\n", run.stderr)

    def test_unproven_shift_is_e720_at_the_operator(self):
        source = "module demo.case\nexport extern \"C\" fn f(a: u32) -> u32 {\n    return (a ^ 1) << 3\n}\n"
        for target in ("native", "wasm"):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "case.crk"
                path.write_text(source)
                result = build(path, Path(directory) / "out", "--no-trap", target=target)
                self.assertEqual(result.returncode, 1)
                self.assertIn("case.crk:3:20: error[E720]: checked u32 shl", result.stderr)

    def test_unproven_index_and_division_are_e720(self):
        cases = {
            "index": "export extern \"C\" fn f(xs: []u8, i: usize) -> u8 { return xs[i] }",
            "checked i32 div": "export extern \"C\" fn g(a: i32, b: i32) -> i32 { return a / b }",
        }
        for operation, body in cases.items():
            with self.subTest(operation=operation), tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / "case.crk"
                source.write_text("module demo.case\n" + body + "\n")
                result = build(source, Path(directory) / "out", "--no-trap")
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(f"error[E720]: {operation}", result.stderr)

    def test_literal_divisor_is_proven(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "case.crk"
            source.write_text("module demo.case\nexport extern \"C\" fn h(a: u32) -> u32 { return (a / 3) >> 1 }\n")
            result = build(source, Path(directory) / "out", "--no-trap")
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_combined_target_still_rejects_freestanding(self):
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run([sys.executable, str(ROOT / "crank"), "build", str(MIX), "-o", directory,
                                     "--target", "both", "--profile", "freestanding"],
                                    capture_output=True, text=True, timeout=60)
            self.assertNotEqual(result.returncode, 0)


class HostedLiteralShiftTests(unittest.TestCase):
    """A literal count to a base:int shift or rotate needs no range check, so
    a hosted Direct Wasm build leaves none, with or without --no-trap."""

    LITERAL = """
export extern "C" fn shl32(x: u32) -> u32 { return int.wrapping_shift_left(x, 31) }
export extern "C" fn rotl64(x: u64) -> u64 { return int.rotate_left(x, 13) }
export extern "C" fn rotr32(x: u32) -> u32 { return int.rotate_right(x, 1) }
"""
    DYNAMIC = "export extern \"C\" fn shl(x: u32, n: u32) -> u32 { return int.wrapping_shift_left(x, n) }"

    def evidence(self, source, output, **options):
        from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
        from crank_lang.frontend.frontend import compile_source
        from crank_lang.backends.c.native_freestanding import no_trap_wasm_evidence
        _, _, checker, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [], [d.message for d in diagnostics])
        build_direct(checker, output, **options)
        return json.loads(no_trap_wasm_evidence(output, (output / "module.wasm").read_bytes()).read_text())

    def test_literal_count_leaves_no_range_check(self):
        for no_trap in (False, True):
            with self.subTest(no_trap=no_trap), tempfile.TemporaryDirectory() as directory:
                evidence = self.evidence(self.LITERAL, Path(directory), no_trap=no_trap)
                self.assertEqual(evidence["unreachable_instructions"], 0)

    def test_dynamic_count_keeps_its_range_check(self):
        with tempfile.TemporaryDirectory() as directory:
            evidence = self.evidence(self.DYNAMIC, Path(directory))
            self.assertEqual(evidence["unreachable_instructions"], 1)

    def test_masked_runtime_count_agrees_with_ordinary_build(self):
        import test_direct_wasm
        source = self.DYNAMIC.replace("x, n)", "x, 31 & n)")
        cases = [("shl", ["1", str(count)]) for count in (32, 33, 63, 4294967295)]
        for no_trap in (False, True):
            with self.subTest(no_trap=no_trap), tempfile.TemporaryDirectory() as directory:
                output = Path(directory)
                evidence = self.evidence(source, output, no_trap=no_trap)
                if no_trap:
                    self.assertEqual(evidence["unreachable_instructions"], 0)
                got = test_direct_wasm.DirectWasmTests.execute(self, output, cases)
                self.assertEqual(got, [{"value": str(v)} for v in (1, 2, 1 << 31, 1 << 31)])

    def test_elided_shift_and_rotates_compute_the_checked_result(self):
        import test_direct_wasm
        cases = [("shl32", ["3"]), ("shl32", ["4294967295"]), ("rotl64", ["18446744073709551615"]),
                 ("rotl64", ["9223372036854775809"]), ("rotr32", ["1"]), ("rotr32", ["6"])]
        word, double = (1 << 32) - 1, (1 << 64) - 1
        expected = [(3 << 31) & word, (word << 31) & word, double,
                    ((9223372036854775809 << 13) | (9223372036854775809 >> 51)) & double, 1 << 31, 3]
        with tempfile.TemporaryDirectory() as directory:
            self.evidence(self.LITERAL, Path(directory))
            got = test_direct_wasm.DirectWasmTests.execute(self, Path(directory), cases)
        self.assertEqual(got, [{"value": str(value)} for value in expected])


class PortableBuiltinTests(unittest.TestCase):
    def test_every_builtin_of_the_emitted_c_is_known_to_gcc_or_guarded(self):
        named = set()
        for source in (*(ROOT / "crank_lang/backends/c").glob("*.py"), *(ROOT / "runtime/c").glob("*.h")):
            names = set(re.findall(r"__builtin_(ia32_[a-z0-9_]+|[a-z_]*[a-z])", source.read_text()))
            if source.name == "c_wasm_tasks.h":
                names -= {"wasm_memory_atomic_wait", "wasm_memory_atomic_notify"}
            named |= names
        self.assertEqual(named - GCC_BUILTINS - GUARDED_BUILTINS, set(), "GCC has no such builtin, or its name is missing here")
        for name in GUARDED_BUILTINS:
            self.assertNotIn(name, GCC_BUILTINS)

    def test_saturating_vectors_have_a_plain_c_fallback(self):
        with tempfile.TemporaryDirectory() as folder:
            source = ROOT / "tests/pass/simd-saturating.crk"
            result = subprocess.run([sys.executable, ROOT / "crank", "build", source, "--target", "native",
                                     "--native-simd", "-o", folder], capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr)
            module = Path(folder) / "module.c"
            emitted = module.read_text()
            # Simulate Clang without these two builtins. Rewrite only the
            # generated source. Windows SDK headers may use the real names.
            fallback = emitted
            for op in ("add", "sub"):
                builtin = f"__builtin_elementwise_{op}_sat"
                self.assertIn(f"#if __has_builtin({builtin})", emitted)
                self.assertIn(f"{builtin}(", emitted)
                fallback = fallback.replace(builtin, f"__builtin_unavailable_{op}_sat")
            plain = Path(folder) / "plain.c"
            plain.write_text(fallback)
            subprocess.run(["clang", "-std=c11", "-Werror=implicit-function-declaration",
                            "-fsyntax-only", plain], check=True, capture_output=True, timeout=60)

    def test_worker_atomics_are_only_visible_to_threaded_wasm32(self):
        header = ROOT / "runtime/c/c_wasm_tasks.h"
        for target in ([], ["--target=wasm32"], ["--target=wasm32", "-matomics"]):
            for enabled in (False, True):
                with self.subTest(target=target, enabled=enabled):
                    flags = ["-DUNI_WASM_TASKS"] if enabled else []
                    result = subprocess.run(["clang", *target, *flags, "-E", "-P", "-x", "c", header],
                                            text=True, capture_output=True, timeout=30)
                    threaded = enabled and "-matomics" in target
                    if enabled and not threaded:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn("require wasm32 with atomics enabled", result.stderr)
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)
                    for name in ("wait32", "notify"):
                        self.assertEqual("__builtin_wasm_memory_atomic_" + name in result.stdout, threaded)

    def test_a_compiler_without_the_clang_builtins_gets_plain_c(self):
        compiler = shutil.which("clang")
        self.assertIsNotNone(compiler)
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            source = ROOT / "tests/pass/rotate-widths.crk"
            self.assertEqual(kernel_k0_checks.emit_c(ROOT, source, folder).returncode, 0)
            text = (folder / "module.c").read_text()
            hidden = text.replace("__has_builtin", "no_such_test")
            for name in ("__builtin_rotate", "__builtin_elementwise"):
                self.assertIn(name, text)
            outputs = []
            for label, code in (("builtin", text), ("plain", hidden)):
                (folder / f"{label}.c").write_text(code)
                target = host_target()
                program = folder / target.program_name
                subprocess.run([compiler, "-std=c11", "-O1", "-fsanitize=undefined", "-fsanitize-trap=undefined", "-w",
                                folder / f"{label}.c", "-o", program, *target.math_library(), *target.link_options()],
                               check=True, capture_output=True, timeout=120)
                outputs.append(subprocess.run([program], check=True, capture_output=True, timeout=60).stdout)
            self.assertEqual(outputs, [b"145 32768\n"] * 2)


if __name__ == "__main__":
    unittest.main()
