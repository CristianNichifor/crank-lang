"""K0 no-trap integer proofs and execution on all three freestanding targets."""
import ctypes
from pathlib import Path
import tempfile
import unittest

from crank_lang.backends.c.backend import build as build_c
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.backends.shared.resource_profile import wasm_opcode_counts
from crank_lang.backends.shared.wasi_target import wasm_imports
from crank_lang.frontend.frontend import Fault, compile_source


TYPES = {
    "i8": ctypes.c_int8, "u8": ctypes.c_uint8,
    "i16": ctypes.c_int16, "u16": ctypes.c_uint16,
    "i32": ctypes.c_int32, "u32": ctypes.c_uint32,
    "i64": ctypes.c_int64, "u64": ctypes.c_uint64, "usize": ctypes.c_uint64,
}
TARGETS = ("native", "clang", "direct")


def operations(bits, signed, high, values):
    mask = (1 << bits) - 1
    for n in (0, 1, bits - 1):
        yield f"shl{n}", f"int.wrapping_shift_left(x, {n})", [x << n for x in values]
        yield f"shr{n}", f"x >> {n}", [x >> n for x in values]
        left = [(x << n) | ((x & mask) >> (bits - n)) for x in values]
        right = [((x & mask) >> n) | (x << (bits - n)) for x in values]
        yield f"rotl{n}", f"int.rotate_left(x, {n})", left
        yield f"rotr{n}", f"int.rotate_right(x, {n})", right
    divisors = [1, 3, high]
    if signed:
        divisors.extend([-2, -3, -high - 1])
    for d in divisors:
        # Crank truncates towards zero. Avoid Python's floor division on negatives.
        quotients = [(-1 if (x < 0) != (d < 0) else 1) * (abs(x) // abs(d)) for x in values]
        suffix = f"neg{-d}" if d < 0 else str(d)
        yield f"div{suffix}", f"x / {d}", quotients
        yield f"mod{suffix}", f"x % {d}", [x - q * d for x, q in zip(values, quotients)]


def matrix():
    source, cases = [], []
    for ty, ctype in TYPES.items():
        bits = ctypes.sizeof(ctype) * 8
        signed = ty.startswith("i")
        high = (1 << (bits - 1 if signed else bits)) - 1
        values = [0, 1, 7, high - 1, high]
        values.extend([-high - 1, -high, -7, -1] if signed else [(1 << (bits - 1)) + 1])
        for operation, expression, expected in operations(bits, signed, high, values):
            name = f"{ty}_{operation}"
            source.append(f'export extern "C" fn {name}(x: {ty}) -> {ty} {{ return {expression} }}')
            for x, result in zip(values, expected):
                cases.append((name, ctype, x, ctype(result).value))
    return "\n".join(source), cases


class KernelIntegerTests(unittest.TestCase):
    def compile(self, source, output, target):
        _, _, checker, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [])
        if target == "direct":
            build_direct(checker, output, profile="freestanding", no_trap=True)
        else:
            build_c(checker, output, target="native" if target == "native" else "wasm",
                    profile="freestanding", no_trap=True)

    def test_wasm_literal_operands(self):
        source, cases = matrix()
        for target in ("clang", "direct"):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as directory:
                output = Path(directory).resolve()
                self.compile(source, output, target)
                self.check_wasm(output, cases)

    def check_wasm(self, output, cases):
        import test_direct_wasm
        binary = (output / "module.wasm").read_bytes()
        self.assertEqual(wasm_imports(binary), [])
        counts = wasm_opcode_counts(binary)
        self.assertEqual(counts.get(0, 0), counts.get("unreachable_after_return", 0))
        calls = [(name, [str(x)]) for name, _, x, _ in cases]
        # Keep the JSON argument below the Windows command line limit.
        results = []
        for offset in range(0, len(calls), 200):
            results.extend(test_direct_wasm.DirectWasmTests.execute(self, output, calls[offset:offset + 200]))
        self.assertEqual(len(results), len(cases))
        for (name, _, x, expected), result in zip(cases, results):
            self.assertEqual(result, {"value": str(expected)}, (name, x))

    def test_unproven_operands(self):
        expressions = ("int.wrapping_shift_left(x, y)", "int.rotate_left(x, y)", "int.rotate_right(x, y)",
                       "x >> y", "x << y", "x / y", "x % y", "x / 0", "x % 0")
        with tempfile.TemporaryDirectory() as directory:
            for target in TARGETS:
                for ty in TYPES:
                    signed_edges = ("x / -1", "x % -1", "x / -0", "x % -0", "x / -y", "x % -y") if ty.startswith("i") else ()
                    for expr in expressions + signed_edges:
                        with self.subTest(target=target, ty=ty, expr=expr):
                            source = f'export extern "C" fn f(x: {ty}, y: {ty}) -> {ty} {{ return {expr} }}'
                            with self.assertRaises(Fault) as caught:
                                self.compile(source, Path(directory), target)
                            self.assertEqual(caught.exception.diagnostic.code, "E720")
