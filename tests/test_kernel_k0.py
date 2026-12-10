"""Kernel slice K0: native freestanding objects and the no-trap rule."""
import ctypes
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MIX = ROOT / "examples" / "freestanding-mix-checksum.uni"
SHIFTING = ROOT / "examples" / "freestanding-kernel.uni"


def build(source, output, *extra, target="native"):
    backend = ("--wasm-backend", "direct") if target == "wasm" else ()
    return subprocess.run([sys.executable, str(ROOT / "uni.py"), "build", str(source), "-o", str(output),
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


class NativeFreestandingTests(unittest.TestCase):
    def test_no_trap_object_has_no_libc_symbol_and_no_trap(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            result = build(MIX, output, "--no-trap", "--release")
            self.assertEqual(result.returncode, 0, result.stderr)
            evidence = json.loads((output / "module.freestanding.json").read_text())
            self.assertEqual(evidence["undefined_symbols"], [])
            self.assertEqual(evidence["trap_instructions"], 0)
            self.assertTrue(evidence["no_trap"])
            undefined = subprocess.run(["nm", "-u", str(output / "module.o")], check=True,
                                       capture_output=True, text=True).stdout
            self.assertEqual(undefined.strip(), "")
            library = output / "module.so"
            subprocess.run(["clang", "-shared", "-nostdlib", str(output / "module.o"), "-o", str(library)],
                           check=True, capture_output=True)
            function = ctypes.CDLL(str(library)).uni_mix_checksum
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
            library = output / "module.so"
            subprocess.run(["clang", "-shared", "-nostdlib", str(output / "module.o"), "-o", str(library)],
                           check=True, capture_output=True)
            function = ctypes.CDLL(str(library)).uni_checksum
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

    def test_unproven_shift_is_e720_at_the_operator(self):
        source = "module demo.case\nexport fn f(a: u32) -> u32 {\n    return (a ^ 1) << 3\n}\n"
        for target in ("native", "wasm"):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "case.uni"
                path.write_text(source)
                result = build(path, Path(directory) / "out", "--no-trap", target=target)
                self.assertEqual(result.returncode, 1)
                self.assertIn("case.uni:3:20: error[E720]: checked u32 shl", result.stderr)

    def test_unproven_index_and_division_are_e720(self):
        cases = {
            "index": "export fn f(xs: []u8, i: usize) -> u8 { return xs[i] }",
            "checked i32 div": "export fn g(a: i32, b: i32) -> i32 { return a / b }",
        }
        for operation, body in cases.items():
            with self.subTest(operation=operation), tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / "case.uni"
                source.write_text("module demo.case\n" + body + "\n")
                result = build(source, Path(directory) / "out", "--no-trap")
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(f"error[E720]: {operation}", result.stderr)

    def test_literal_divisor_is_proven(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "case.uni"
            source.write_text("module demo.case\nexport fn h(a: u32) -> u32 { return (a / 3) >> 1 }\n")
            result = build(source, Path(directory) / "out", "--no-trap")
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_combined_target_still_rejects_freestanding(self):
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run([sys.executable, str(ROOT / "uni.py"), "build", str(MIX), "-o", directory,
                                     "--target", "both", "--profile", "freestanding"],
                                    capture_output=True, text=True, timeout=60)
            self.assertNotEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
