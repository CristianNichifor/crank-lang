"""K0 no-trap integer proofs and execution on all three freestanding targets."""
import ctypes
import json
import subprocess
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

GUARDED_SLICE = """
export extern "C" fn pick(xs: []u8, x: i32) -> u8 {
    if xs.len < 4 { return 0 }
    return xs[(x & 1) * 2 + 1]
}

export extern "C" fn reverse(xs: []u8, x: i32) -> u8 {
    if xs.len >= 4 { return xs[3 - (x & 3)] }
    return 0
}

export extern "C" fn combine(src: []u8, keys: []u8, table: []u8) -> u8 {
    if src.len < 4 or keys.len < src.len or table.len < keys.len { return 0 }
    mut total: u8 = 0
    for i in 0..src.len {
        let key = keys[i]
        total = int.wrapping_add(total, src[i] ^ table[(key & 1) * 2 + 1])
    }
    return total
}
"""
SLICE_CASES = [(name, length, x, result if length >= 4 else 0)
               for name, results in (("pick", (12, 14, 12, 14, 12, 14)), ("reverse", (14, 11, 14, 13, 12, 11)))
               for length in (0, 3, 4)
               for x, result in zip((-2147483648, -1, 0, 1, 2, 3), results, strict=True)]


# Lengths of src, keys and table. Each failed comparison must exit before the loop.
COMBINE_CASES = [(0, 0, 0, 0), (3, 4, 4, 0), (4, 3, 4, 0), (4, 4, 3, 0),
                 (4, 4, 4, 12), (4, 5, 6, 12), (5, 5, 5, 19)]


def operations(bits, signed, high, values):
    mask = (1 << bits) - 1
    for n in (0, 1, bits // 2, bits - 1):
        yield f"shl{n}", f"int.wrapping_shift_left(x, {n})", [x << n for x in values]
        yield f"shr{n}", f"x >> {n}", [x >> n for x in values]
        left = [(x << n) | ((x & mask) >> (bits - n)) for x in values]
        right = [((x & mask) >> n) | (x << (bits - n)) for x in values]
        yield f"rotl{n}", f"int.rotate_left(x, {n})", left
        yield f"rotr{n}", f"int.rotate_right(x, {n})", right
    # A packed table offset reaches the upper endpoint exactly.
    yield "offset", f"(x & {high >> 2}) * 4 + 3", [(x & (high >> 2)) * 4 + 3 for x in values]
    yield "reverse", f"{high} - ({high} & x)", [high - (high & x) for x in values]
    yield "sum", f"(x & {high - 1}) + (1 & x)", [(x & (high - 1)) + (1 & x) for x in values]
    if signed:
        # A negative factor reverses the endpoints. Hit MIN without underflow.
        yield "negative", f"-2 * (x & {(high + 1) // 2})", [-2 * (x & ((high + 1) // 2)) for x in values]
        yield "mixed", "((x & 15) - 8) * (((x >> 4) & 15) - 8)", [
            ((x & 15) - 8) * (((x >> 4) & 15) - 8) for x in values]
        yield "delta", f"(x & 1) - (x & {high})", [(x & 1) - (x & high) for x in values]
    # Checked left shifts need bounds on both the count and the shifted value.
    n = bits // 2
    field = high >> n
    yield "field_shl", f"(x & {field}) << {n}", [(x & field) << n for x in values]
    yield "field_dynamic", f"({field} & x) << (x & {n})", [(field & x) << (x & n) for x in values]
    top = bits - 2 if signed else bits - 1
    yield "field_high", f"1 << (x & {top})", [1 << (x & top) for x in values]
    # The count and divisor depend on a runtime input, including MIN and -1.
    counts = [x & (bits - 1) for x in values]
    yield "masked_shr", f"x >> (x & {bits - 1})", [x >> n for x, n in zip(values, counts)]
    yield "masked_shl", f"int.wrapping_shift_left(x, x & {bits - 1})", [x << n for x, n in zip(values, counts)]
    yield "masked_rotl", f"int.rotate_left(x, {bits - 1} & x)", [
        (x << n) | ((x & mask) >> (bits - n)) for x, n in zip(values, counts)]
    yield "masked_rotr", f"int.rotate_right(x, x & {bits - 1})", [
        ((x & mask) >> n) | (x << (bits - n)) for x, n in zip(values, counts)]
    divisor = f"({high} & x)" if signed else "x"
    divisors = [(x & high) | 1 for x in values]
    quotients = [(-1 if x < 0 else 1) * (abs(x) // d) for x, d in zip(values, divisors)]
    yield "masked_div", f"x / ({divisor} | 1)", quotients
    yield "masked_rem", f"x % (1 | {divisor})", [x - q * d for x, q, d in zip(values, quotients, divisors)]
    yield "floor_div_masked", f"int.floor_div(x, {divisor} | 1)", [x // d for x, d in zip(values, divisors)]
    yield "floor_rem_masked", f"int.floor_rem(x, 1 | {divisor})", [x % d for x, d in zip(values, divisors)]
    divisors = [1, 3, high]
    if signed:
        # The two most negative divisors differ by one. At MIN the
        # corresponding remainders must be -1 and 0, respectively.
        divisors.extend([-2, -3, -high, -high - 1])
        # MIN floor_rem -1 is zero even though MIN floor_div -1 would overflow.
        yield "floor_rem_neg1", "int.floor_rem(x, -1)", [0] * len(values)
    for d in divisors:
        # Crank truncates towards zero. Avoid Python's floor division on negatives.
        quotients = [(-1 if (x < 0) != (d < 0) else 1) * (abs(x) // abs(d)) for x in values]
        suffix = f"neg{-d}" if d < 0 else str(d)
        # Python's // and % follow Crank's floor operations, including the sign of the divisor.
        yield f"floor_div{suffix}", f"int.floor_div(x, {d})", [x // d for x in values]
        yield f"floor_rem{suffix}", f"int.floor_rem(x, {d})", [x % d for x in values]
        yield f"div{suffix}", f"x / {d}", quotients
        yield f"mod{suffix}", f"x % {d}", [x - q * d for x, q in zip(values, quotients)]

    # Exercise the intermediate lane width before a signed shift or division.
    # A wider backend carrier must not retain bits shifted out of a narrow lane.
    shifted = [(x << 1) & mask for x in values]
    if signed:
        shifted = [x if x <= high else x - (mask + 1) for x in shifted]
    yield "wrap_shr", "int.wrapping_shift_left(x, 1) >> 1", [x >> 1 for x in shifted]
    if signed:
        yield "wrap_div", "int.wrapping_shift_left(x, 1) / -2", [x // -2 for x in shifted]
        yield "wrap_rem", "int.wrapping_shift_left(x, 1) % -3", [
            (abs(x) % 3) * (-1 if x < 0 else 1) for x in shifted]


def matrix():
    source, cases = [], []
    for ty, ctype in TYPES.items():
        bits = ctypes.sizeof(ctype) * 8
        signed = ty.startswith("i")
        high = (1 << (bits - 1 if signed else bits)) - 1
        values = [0, 1, 7, high // 2 + 1, high - 1, high]
        values.extend([-high - 1, -high, -7, -1] if signed else [(1 << (bits - 1)) + 1])
        table = f"TABLE_{ty.upper()}"
        source.append(f"const {table}: [4]{ty} = [4]{ty} {{ 11, 12, 13, 14 }}")
        lookups = [
            ("lookup", f"{table}[x & 3]", [11 + (x & 3) for x in values]),
            ("stride", f"{table}[(x & 1) * 2 + 1]", [12 + (x & 1) * 2 for x in values]),
            ("reverse_lookup", f"{table}[3 - (3 & x)]", [14 - (x & 3) for x in values]),
        ]
        for operation, expression, expected in [*operations(bits, signed, high, values), *lookups]:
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

    def test_guarded_slice_wasm(self):
        runner = """
import fs from 'node:fs';
const {instance: {exports: e}} = await WebAssembly.instantiate(fs.readFileSync(process.argv[1]), {});
new Uint8Array(e.memory.buffer, 1024, 5).set([11, 12, 13, 14, 15]);
const results = JSON.parse(process.argv[2]).map(([name, len, x]) => e[name](1024, len, x));
new Uint8Array(e.memory.buffer, 1032, 5).set([0, 1, 0, 1, 0]);
new Uint8Array(e.memory.buffer, 1040, 6).set([99, 8, 99, 15, 99, 99]);
for (const [a, b, c] of JSON.parse(process.argv[3])) {
    results.push(e.combine(1024, a, 1032, b, 1040, c));
}
console.log(JSON.stringify(results));
"""
        for target in ("clang", "direct"):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as directory:
                output = Path(directory).resolve()
                self.compile(GUARDED_SLICE, output, target)
                module = output / "module.wasm"
                binary = module.read_bytes()
                self.assertEqual(wasm_imports(binary), [])
                counts = wasm_opcode_counts(binary)
                self.assertEqual(counts.get(0, 0), counts.get("unreachable_after_return", 0))
                result = subprocess.run(["node", "--input-type=module", "-e", runner, str(module),
                                         json.dumps(SLICE_CASES), json.dumps(COMBINE_CASES)],
                                        check=True, capture_output=True, timeout=30)
                self.assertEqual(json.loads(result.stdout), [case[-1] for case in SLICE_CASES + COMBINE_CASES])

    def test_slice_guard_limits(self):
        bodies = (
            "if xs.len < 3 { return 0 } return xs[x & 3]",
            "if xs.len < 4 { return 0 } return ys[x & 3]",
            "if xs.len >= 4 { return 0 } return xs[x & 3]",
            "if xs.len < 4 { return 0 } return xs[(x & 3) - 1]",
            "if xs.len < 4 { return 0 } return xs[(x & 1) * 2 + 2]",
            "if xs.len < 4 { return 0 } return xs[(x + 1) & 3]",
        )
        with tempfile.TemporaryDirectory() as directory:
            for target in TARGETS:
                for body in bodies:
                    with self.subTest(target=target, body=body):
                        source = f'export extern "C" fn pick(xs: []u8, ys: []u8, x: i32) -> u8 {{ {body} }}'
                        with self.assertRaises(Fault) as caught:
                            self.compile(source, Path(directory), target)
                        self.assertEqual(caught.exception.diagnostic.code, "E720")

    def test_slice_length_chain_requires_every_link(self):
        bodies = (
            "if a.len < 4 or b.len < a.len or c.len > b.len { return 0 } return c[x & 3]",
            "if a.len < 4 or c.len < b.len { return 0 } return c[x & 3]",
            "if a.len < 3 or b.len < a.len or c.len < b.len { return 0 } return c[x & 3]",
            "if a.len < 4 or b.len < a.len or c.len < b.len { return 0 } c = d return c[x & 3]",
            "if a.len < 4 or b.len < a.len or c.len < b.len { return 0 } return c[(x & 3) + 1]",
            "if a.len < 4 or b.len < a.len or c.len < b.len { return 0 } "
            "mut i: usize = 0 if i < a.len { i = c.len return c[i] } return 0",
        )
        signature = 'export extern "C" fn pick(a: []u8, b: []u8, c: mut []u8, d: mut []u8, x: i32) -> u8'
        for target in TARGETS:
            for body in bodies:
                with self.subTest(target=target, body=body), tempfile.TemporaryDirectory() as directory:
                    with self.assertRaises(Fault) as caught:
                        self.compile(f"{signature} {{ {body} }}", Path(directory), target)
                    self.assertEqual(caught.exception.diagnostic.code, "E720")
                    self.assertIn("index can trap", caught.exception.diagnostic.message)

    def test_slice_guard_does_not_survive_rebinding(self):
        source = """
export extern "C" fn pick(xs: mut []u8, ys: mut []u8, x: i32) -> u8 {
    if xs.len < 4 { return 0 }
    xs = ys
    return xs[x & 3]
}
"""
        for target in TARGETS:
            with self.subTest(target=target), tempfile.TemporaryDirectory() as directory:
                with self.assertRaises(Fault) as caught:
                    self.compile(source, Path(directory), target)
                self.assertEqual(caught.exception.diagnostic.code, "E720")
                self.assertIn("index can trap", caught.exception.diagnostic.message)

    def test_unproven_lookups(self):
        # A mask does not establish a lower bound on a slice length. A fixed
        # table still needs both index bounds and every intermediate check.
        table = "const TABLE: [4]i32 = [4]i32 { 11, 12, 13, 14 }"
        expressions = ("TABLE[x & 4]", "TABLE[(x & 3) - 1]", "TABLE[(x & 1) * 2 + 2]",
                       "TABLE[(x + 1) & 3]", "TABLE[x & -1]", "TABLE[x]", "xs[x & 3]")
        with tempfile.TemporaryDirectory() as directory:
            for target in TARGETS:
                for expr in expressions:
                    with self.subTest(target=target, expr=expr):
                        source = table + f'\nexport extern "C" fn f(x: i32, xs: []i32) -> i32 {{ return {expr} }}'
                        with self.assertRaises(Fault) as caught:
                            self.compile(source, Path(directory), target)
                        self.assertEqual(caught.exception.diagnostic.code, "E720")

    def test_unproven_operands(self):
        expressions = ("int.wrapping_shift_left(x, y)", "int.rotate_left(x, y)", "int.rotate_right(x, y)",
                       "x >> y", "x << y", "x << 1", "x / y", "x % y", "x / 0", "x % 0",
                       "int.floor_div(x, y)", "int.floor_rem(x, y)", "int.floor_div(x, y & 1)",
                       "int.floor_rem(x, y | 0)", "int.floor_div(x, (y + 1) | 1)")
        with tempfile.TemporaryDirectory() as directory:
            for target in TARGETS:
                for ty, ctype in TYPES.items():
                    width = ctypes.sizeof(ctype) * 8
                    high = (1 << (width - 1 if ty.startswith("i") else width)) - 1
                    limit = (high >> 1) + 1
                    edges = (f"(x & {limit}) * 2", f"(x & {high}) + (y & 1)",
                             f"(x & {high >> 2}) * 4 + 4", f"((x & {limit}) * 2) - 1",
                             "(x + 1) * 0", "x * y", "x - y",
                             f"(x & {limit}) << 1", f"({limit} & x) << (y & 1)",
                             f"(x & 1) << (y & {width})", "((x + 1) & 1) << 1",
                             "(x & 1) << ((y + 1) & 1)",
                             f"x >> {width}", f"x << {width}", f"x >> (y & {width})",
                             f"x << (y & {width - 1})", f"x >> ((y + 1) & {width - 1})",
                             f"int.wrapping_shift_left(x, y & {width})", f"int.rotate_left(x, {width} & y)",
                             f"int.rotate_right(x, y | {width - 1})", f"int.rotate_left(x, (y + 1) & {width - 1})",
                             "x / (y | 0)", "x % (y & 1)")
                    if ty.startswith("i"):
                        # Only one of the four endpoint products falls below MIN.
                        edges += (f"((x & {high}) - {limit + 1}) * (y & 2)",
                                  f"-2 * (x & {limit + 1})", f"{-high - 1} - (x & 1)",
                                  "(x & -1) << 1", "(x & 1) << (y & -1)", "(x & 1) << -1",
                                  "x >> -1", "x << -1", "x / -1", "x % -1",
                                  "x / -0", "x % -0", "x / -y", "x % -y",
                                  "x / (y | 1)", "x % (1 | y)", "x / ((y & -1) | 1)",
                                  "int.floor_div(x, -1)", "int.floor_div(x, y | 1)")
                    else:
                        edges += ("(x & 1) - (y & 1)", f"{high - 1} - (x & {high})")
                    for expr in expressions + edges:
                        with self.subTest(target=target, ty=ty, expr=expr):
                            source = f'export extern "C" fn f(x: {ty}, y: {ty}) -> {ty} {{ return {expr} }}'
                            with self.assertRaises(Fault) as caught:
                                self.compile(source, Path(directory), target)
                            self.assertEqual(caught.exception.diagnostic.code, "E720")
