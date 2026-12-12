"""Execute generated numeric helpers in Node against mathematical boundaries."""
import base64
from dataclasses import FrozenInstanceError
import json
import math
import random
import shutil
import struct
import subprocess
import unittest

from crank_lang.backends.shared.backend_ops import numeric_type
from crank_lang.backends.direct_wasm.wasm_binary import Module
from crank_lang.backends.direct_wasm import wasm_numeric as numeric


TYPES = ("i32", "u32", "u8", "i64", "u64", "usize", "f32", "f64")
INTEGERS = TYPES[:-2]
TRAP = "trap"


def f32(value):
    try:
        return struct.unpack("f", struct.pack("f", value))[0]
    except OverflowError:
        return math.copysign(math.inf, value)


def number_text(value):
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "Infinity" if value > 0 else "-Infinity"
        if value == 0 and math.copysign(1, value) < 0:
            return "-0"
    return str(value)


@unittest.skipUnless(shutil.which("node"), "Node is required for Wasm execution")
class WasmNumericTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        module = Module()
        cls.helpers, cls.exports = {}, {}
        for ty in TYPES:
            requests = [("arithmetic", op, ty) for op in
                        (("+", "-", "*", "/") if ty.startswith("f") else
                         ("+", "-", "*", "/", "%", "<<", ">>", "&", "|", "^"))]
            requests += [("comparison", op, ty) for op in ("==", "!=", "<", "<=", ">", ">=")]
            requests += [("cast", ty, dst) for dst in TYPES]
            if ty.startswith("f"):
                requests += [("sqrt", ty), ("negate", ty)]
            for key in requests:
                helper = getattr(numeric, key[0])(*key[1:])
                name = "h" + str(len(cls.helpers))
                index = module.declare_function(helper.params, helper.result, export=name)
                module.define_function(index, helper.locals, helper.code)
                cls.helpers[key], cls.exports[key] = helper, name
        cls.module = base64.b64encode(module.encode()).decode()

    def execute(self, cases):
        requests = []
        for key, args, expected in cases:
            helper = self.helpers[key]
            requests.append({"name": self.exports[key], "types": helper.params,
                             "args": [number_text(a) for a in args]})
        script = r'''
const fs = require('fs');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const exports = new WebAssembly.Instance(new WebAssembly.Module(
    Buffer.from(input.module, 'base64'))).exports;
const results = input.cases.map(c => {
    const args = c.args.map((x, i) => c.types[i] === 'i64' ? BigInt(x) : Number(x));
    try {
        const value = exports[c.name](...args);
        return Object.is(value, -0) ? '-0' : String(value);
    } catch (error) {
        if (!(error instanceof WebAssembly.RuntimeError)) throw error;
        return 'trap';
    }
});
process.stdout.write(JSON.stringify(results));
'''
        run = subprocess.run(["node", "-e", script],
                             input=json.dumps({"module": self.module, "cases": requests}),
                             text=True, capture_output=True, timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)
        actuals = json.loads(run.stdout)
        self.assertEqual(len(actuals), len(cases))
        for (key, args, expected), actual in zip(cases, actuals):
            with self.subTest(helper=key, args=args):
                if expected == TRAP:
                    self.assertEqual(actual, TRAP)
                elif self.helpers[key].result.startswith("i"):
                    bits = int(self.helpers[key].result[1:])
                    signed = (int(expected) + 2 ** (bits - 1)) % 2 ** bits - 2 ** (bits - 1)
                    self.assertEqual(actual, str(signed))
                elif math.isnan(expected):
                    self.assertEqual(actual, "NaN")
                elif expected == 0:
                    self.assertNotEqual(actual, TRAP)
                    self.assertEqual(float(actual), 0)
                    self.assertEqual(actual == "-0", math.copysign(1, expected) < 0)
                else:
                    self.assertNotEqual(actual, TRAP)
                    self.assertEqual(float(actual), expected)

    def test_integer_arithmetic_against_exact_oracle(self):
        rng = random.Random(196403)
        cases = []
        for ty in INTEGERS:
            bounds = numeric_type(ty).bounds
            lo, hi = bounds.lower, bounds.upper - 1
            edges = sorted({lo, lo + 1, hi, hi - 1, 0, 1, 2,
                            *([-1, -2] if lo < 0 else [])})
            pairs = [(a, b) for a in edges for b in edges]
            pairs += [(rng.randint(lo, hi), rng.randint(lo, hi)) for _ in range(80)]
            for a, b in pairs:
                for op in ("+", "-", "*", "/", "%", "&", "|", "^"):
                    if op in ("/", "%"):
                        if b == 0:
                            expected = TRAP
                        else:
                            q = (abs(a) // abs(b)) * (-1 if (a < 0) != (b < 0) else 1)
                            expected = q if op == "/" else a - q * b
                    else:
                        expected = {"+": lambda: a + b, "-": lambda: a - b,
                                    "*": lambda: a * b, "&": lambda: a & b,
                                    "|": lambda: a | b, "^": lambda: a ^ b}[op]()
                    if expected != TRAP and not lo <= expected <= hi:
                        expected = TRAP
                    cases.append((("arithmetic", op, ty), (a, b), expected))
        self.execute(cases)

    def test_i64_multiply_near_square_root_and_quotient_limits(self):
        cases = []
        for ty in ("i64", "u64", "usize"):
            bounds = numeric_type(ty).bounds
            limits = (bounds.upper - 1, abs(bounds.lower))
            for b in (1, 2, 3, 7, 3037000499, 3037000500, 4294967295, 4294967296):
                for limit in limits:
                    for a in (limit // b - 1, limit // b, limit // b + 1):
                        for sa, sb in ((1, 1), (-1, 1), (1, -1), (-1, -1)):
                            x, y = sa * a, sb * b
                            if not bounds.contains(x) or not bounds.contains(y):
                                continue
                            result = x * y
                            cases.append((("arithmetic", "*", ty), (x, y),
                                          result if bounds.contains(result) else TRAP))
        self.execute(cases)

    def test_shift_counts_and_checked_negative_left_shift(self):
        cases = []
        for ty in INTEGERS:
            t = numeric_type(ty)
            lo, hi = t.bounds.lower, t.bounds.upper - 1
            values = [lo, hi, 0, 1, 2] + ([-1, -2] if t.signed else [])
            counts = [0, 1, t.bits - 1, t.bits, t.bits + 1, hi]
            if t.signed:
                counts += [-1, lo]
            for op in ("<<", ">>"):
                for a in values:
                    for b in counts:
                        if not 0 <= b < t.bits:
                            expected = TRAP
                        else:
                            expected = a << b if op == "<<" else a >> b
                            if not t.bounds.contains(expected):
                                expected = TRAP
                        cases.append((("arithmetic", op, ty), (a, b), expected))
        self.execute(cases)

    def test_all_integer_cast_pairs_at_boundaries(self):
        cases = []
        for source in INTEGERS:
            src = numeric_type(source)
            for target in INTEGERS:
                dst = numeric_type(target)
                values = {0, 1, src.bounds.lower, src.bounds.upper - 1,
                          dst.bounds.lower - 1, dst.bounds.lower,
                          dst.bounds.upper - 1, dst.bounds.upper, -1}
                for value in values:
                    if src.bounds.contains(value):
                        cases.append((("cast", source, target), (value,),
                                      value if dst.bounds.contains(value) else TRAP))
        self.execute(cases)

    def test_float_to_integer_truncation_bounds_and_nonfinite(self):
        cases = []
        for source in ("f32", "f64"):
            for target in INTEGERS:
                bounds = numeric_type(target).bounds
                values = [math.nan, math.inf, -math.inf, 0.0, -0.0, -0.99,
                          -1.0, 255.99, -2147483648.9,
                          float(bounds.lower), float(bounds.upper),
                          math.nextafter(float(bounds.lower), -math.inf),
                          math.nextafter(float(bounds.upper), -math.inf)]
                # Adjacent f32 values near powers of two (not f64 neighbours).
                values += [float(bounds.upper) * (1 - 2 ** -24),
                           float(bounds.lower) * (1 + 2 ** -23)]
                for value in values:
                    actual = f32(value) if source == "f32" else value
                    expected = TRAP
                    if math.isfinite(actual) and bounds.contains(math.trunc(actual)):
                        expected = math.trunc(actual)
                    cases.append((("cast", source, target), (value,), expected))
        self.execute(cases)

    def test_casts_to_float(self):
        cases = []
        for source in TYPES:
            if source.startswith("f"):
                values = [0.0, -0.0, 1.1, -1.1, 1e38, 1e308, math.inf, -math.inf, math.nan]
            else:
                bounds = numeric_type(source).bounds
                values = [0, 1, bounds.lower, bounds.upper - 1]
            for target in ("f32", "f64"):
                for value in values:
                    actual = f32(value) if source == "f32" else value
                    expected = f32(actual) if target == "f32" else float(actual)
                    cases.append((("cast", source, target), (value,), expected))
        self.execute(cases)

    def test_float_arithmetic_signed_zero_nan_and_overflow(self):
        cases = []
        for ty in ("f32", "f64"):
            for a, b in [(0.0, -0.0), (-0.0, -0.0), (-0.0, 2.0),
                         (1.0, -0.0), (math.inf, math.inf), (math.nan, 1.0),
                         (1.5, 2.0), (1e30, 1e30), (1e308, 1e308)]:
                x, y = (f32(a), f32(b)) if ty == "f32" else (a, b)
                for op in ("+", "-", "*", "/"):
                    if op == "/" and y == 0:
                        # IEEE 754; Python raises for a zero float divisor.
                        expected = (math.nan if x != x or x == 0 else
                                    math.copysign(math.inf, x) * math.copysign(1.0, y))
                    else:
                        expected = {"+": lambda: x + y, "-": lambda: x - y,
                                    "*": lambda: x * y, "/": lambda: x / y}[op]()
                    if ty == "f32":
                        expected = f32(expected)
                    cases.append((("arithmetic", op, ty), (a, b), expected))
        self.execute(cases)

    def test_comparisons_signed_unsigned_and_nan(self):
        cases = []
        for ty in TYPES:
            t = numeric_type(ty)
            values = ([0.0, -0.0, math.nan, math.inf, -math.inf, 1.5]
                      if t.signed is None else [t.bounds.lower, t.bounds.upper - 1, 0, 1])
            for a in values:
                for b in values:
                    for op, expected in (("==", a == b), ("!=", a != b), ("<", a < b),
                                         ("<=", a <= b), (">", a > b), (">=", a >= b)):
                        cases.append((("comparison", op, ty), (a, b), int(expected)))
        self.execute(cases)

    def test_sqrt_and_negation_preserve_signed_zero(self):
        cases = []
        for ty in ("f32", "f64"):
            for value in (0.0, -0.0, 4.0, 2.0, -1.0, math.inf, -math.inf, math.nan):
                root = TRAP if value < 0 else math.sqrt(value)
                if root != TRAP and ty == "f32":
                    root = f32(root)
                cases += [(("sqrt", ty), (value,), root),
                          (("negate", ty), (value,), -value)]
        self.execute(cases)


class NumericApiTests(unittest.TestCase):
    def test_immutable_helper_and_invalid_requests(self):
        helper = numeric.arithmetic("+", "i64")
        self.assertIsInstance(hash(helper), int)
        with self.assertRaises(FrozenInstanceError):
            helper.code = b""
        for request in (lambda: numeric.arithmetic("%", "f64"),
                        lambda: numeric.arithmetic("<<", "f32"),
                        lambda: numeric.arithmetic("**", "i32"),
                        lambda: numeric.cast("bool", "i32"),
                        lambda: numeric.cast("i32", "isize"),
                        lambda: numeric.comparison("and", "i32"),
                        lambda: numeric.sqrt("i32"),
                        lambda: numeric.negate("i64")):
            with self.assertRaises(ValueError):
                request()


if __name__ == "__main__":
    unittest.main()
