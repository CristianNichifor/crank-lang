#!/usr/bin/env python3
"""Measure the errors of core:math against values computed here with decimal.

    python3 tools/checks/math_accuracy.py [--samples N] [--seed N] [--only NAME ...] [--rows]

Builds the functions as a native library and compares them, one argument at a
time, with a reference of 60 digits or more: exp and ln are those of Python's
decimal, the others are series and identities below. The reference shares no
code and no number with tools/gen_math_tables.py. The error is in units in the
last place (ulp) of the exact result; a correctly rounded result has at most
0.5. The largest error seen is a measurement, not a bound. --rows prints the
table of tests/pass/math.crk, with the results of this machine's native build.
"""
import argparse
import ctypes
from decimal import Decimal as D, getcontext, localcontext
import math
from pathlib import Path
import random
import struct
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]

ONE_ARGUMENT = ("exp exp2 expm1 ln log2 log10 log1p sin cos tan asin acos atan sinh cosh tanh cbrt "
                "floor ceil trunc round round_ties_even abs").split()
TWO_ARGUMENTS = "pow atan2 hypot fmod min max copysign".split()
getcontext().prec = 60
getcontext().Emax, getcontext().Emin = 10 ** 9, -10 ** 9


def program():
    source = 'import "core:math"\n\n'
    for name in ONE_ARGUMENT:
        source += f'export extern "C" fn m_{name}(x: f64) -> f64 {{ return math.{name}(x) }}\n'
    for name in TWO_ARGUMENTS:
        source += f'export extern "C" fn m_{name}(x: f64, y: f64) -> f64 {{ return math.{name}(x, y) }}\n'
    return source


def machin():
    """pi with 420 digits, enough to reduce the largest f64."""
    with localcontext() as context:
        context.prec = 430

        def inverse(n):
            power = total = D(1) / n
            k, sign = 1, 1
            while power > D(10) ** -425:
                power /= n * n
                k, sign = k + 2, -sign
                total += sign * power / k
            return total
        return 4 * (4 * inverse(5) - inverse(239))


PI = machin()


def sine_cosine(x):
    """Sine and cosine of a Decimal by reduction to pi / 4 and Taylor series."""
    with localcontext() as context:
        context.prec = max(90, 90 + x.adjusted())
        quarter = (x / (PI / 2)).to_integral_value()
        rest = x - quarter * (PI / 2)
        quarter = int(quarter % 4)
    rest = +rest
    square = rest * rest
    values = []
    for start, k in ((rest, 1), (D(1), 0)):
        term = total = start
        while term and abs(term) > abs(total) * D(10) ** -62:
            term = -term * square / ((k + 1) * (k + 2))
            total += term
            k += 2
        values.append(total)
    sine, cosine = values
    return ((sine, cosine), (cosine, -sine), (-sine, -cosine), (-cosine, sine))[quarter]


def angle(y, x):
    """atan2 of Decimals: a guess in f64, corrected by the angle that is left after turning back."""
    scale = max(abs(x), abs(y))
    guess = D(math.atan2(y / scale, x / scale))
    if not guess: guess = y / x  # too small for f64
    sine, cosine = sine_cosine(guess)
    left = (y * cosine - x * sine) / (x * cosine + y * sine)
    return guess + left - left ** 3 / 3


def minus_one(x):
    if abs(x) > D("0.001"): return x.exp() - 1
    return sum(x ** k / math.factorial(k) for k in range(1, 21))


def log_plus_one(x):
    if abs(x) > D("0.001"): return (1 + x).ln()
    return sum(-(-x) ** k / k for k in range(1, 22))


def tangent(x):
    sine, cosine = sine_cosine(x)
    return sine / cosine


def power(x, y):
    with localcontext() as context:
        context.prec = 90
        value = (abs(x).ln() * y).exp()
    return -value if x < 0 and y == y.to_integral_value() and y % 2 else value


REFERENCE = {
    "exp": D.exp, "exp2": lambda x: (x * D(2).ln()).exp(), "expm1": minus_one,
    "ln": D.ln, "log2": lambda x: x.ln() / D(2).ln(), "log10": lambda x: x.ln() / D(10).ln(), "log1p": log_plus_one,
    "sin": lambda x: sine_cosine(x)[0], "cos": lambda x: sine_cosine(x)[1], "tan": tangent,
    "asin": lambda x: angle(x, ((1 - x) * (1 + x)).sqrt()), "acos": lambda x: angle(((1 - x) * (1 + x)).sqrt(), x),
    "atan": lambda x: angle(x, D(1)),
    "sinh": lambda x: (minus_one(x) - minus_one(-x)) / 2, "cosh": lambda x: (x.exp() + (-x).exp()) / 2,
    "tanh": lambda x: minus_one(2 * x) / (minus_one(2 * x) + 2),
    "cbrt": lambda x: (abs(x).ln() / 3).exp().copy_sign(x),
    "pow": power, "atan2": angle, "hypot": lambda x, y: (x * x + y * y).sqrt(),
}


def ulp(value):
    """The distance of f64 values around a nonzero Decimal."""
    size = abs(value)
    exponent = math.floor(size.log10() / D(2).log10())
    if D(2) ** exponent > size: exponent -= 1
    if D(2) ** (exponent + 1) <= size: exponent += 1
    return D(2) ** (max(exponent, -1022) - 52)


LIMIT = D(2) ** 1024 - D(2) ** 970


def error(result, exact):
    """Error in ulp; infinity where a finite result is due or the reverse."""
    if math.isnan(result): return math.inf
    if abs(exact) >= LIMIT: return 0.0 if math.isinf(result) and (result > 0) == (exact > 0) else math.inf
    if math.isinf(result): return math.inf
    if not exact: return 0.0 if result == 0 else math.inf
    return float(abs(D(result) - exact) / ulp(exact))


def from_bits(bits):
    return struct.unpack("<d", struct.pack("<Q", bits))[0]


def any_size(rng, low=-1022, high=1023, signed=True):
    value = math.ldexp(1 + rng.random(), rng.randint(low, high))
    return -value if signed and rng.random() < 0.5 else value


def near(rng, value):
    """A neighbour of value, at most a few hundred steps or a small part away."""
    if rng.random() < 0.5:
        for _ in range(rng.randint(0, 3)): value = math.nextafter(value, rng.choice((-math.inf, math.inf)))
        return value
    return value * (1 + rng.choice((-1, 1)) * 2.0 ** -rng.uniform(4, 52))


def closest_to_quarter_turns():
    """For every exponent the f64 nearest to a multiple of pi / 2 (continued fractions)."""
    out = []
    with localcontext() as context:
        context.prec = 420
        for exponent in range(-52, 971):
            ratio = D(2) ** exponent / (PI / 2)
            before, now, rest = (0, 1), (1, int(ratio)), ratio - int(ratio)
            while rest:
                rest = 1 / rest
                whole = int(rest)
                rest -= whole
                before, now = now, (whole * now[0] + before[0], whole * now[1] + before[1])
                if now[0] >= 2 ** 53: break
                if now[0] >= 2 ** 52: out.append(math.ldexp(now[0], exponent))
            m = before[0]
            if m and before[1]:
                m *= (2 ** 53 - 1) // m
                if m >= 2 ** 52: out.append(math.ldexp(m, exponent))
    return out


def arguments(name, rng, count):
    def exponent_argument(low, high):
        kind = rng.random()
        if kind < 0.5: return rng.uniform(low, high)
        if kind < 0.7: return rng.uniform(-2, 2)
        if kind < 0.85: return any_size(rng, -60, 3)
        return near(rng, rng.choice((low, high)))

    def angle_argument():
        kind = rng.random()
        if kind < 0.35: return rng.uniform(-10, 10)
        if kind < 0.55: return any_size(rng, -40, 40)
        if kind < 0.8: return near(rng, rng.randint(1, 2 ** rng.randint(1, 40)) * (math.pi / 2))
        return any_size(rng, 10)

    def positive():
        kind = rng.random()
        if kind < 0.4: return near(rng, 1.0)
        if kind < 0.6: return rng.uniform(0.3, 3)
        if kind < 0.7: return from_bits(rng.randint(1, 2 ** rng.randint(1, 52) - 1))
        return any_size(rng, signed=False)

    def unit():
        kind = rng.random()
        if kind < 0.6: return rng.uniform(-1, 1)
        return any_size(rng, -40, -1) if kind < 0.8 else max(-1.0, min(1.0, near(rng, rng.choice((-1, 1)))))

    def power_arguments():
        kind = rng.random()
        if kind < 0.3: return rng.uniform(0, 30), rng.uniform(-20, 20)
        if kind < 0.4: return float(rng.randint(-50, 50) or 3), float(rng.randint(-30, 30))
        x = near(rng, 1.0) if kind < 0.7 else positive()
        if x in (0, 1): x = 2.0
        edge = rng.choice((709.7827, -708.39, -745.1, rng.uniform(-745, 710)))
        return x, near(rng, edge / math.log(x))

    single = {"exp": lambda: exponent_argument(-745.13, 709.78), "exp2": lambda: exponent_argument(-1074, 1023.999),
              "expm1": lambda: exponent_argument(-40, 709.78), "sinh": lambda: exponent_argument(-710.47, 710.47),
              "cosh": lambda: exponent_argument(-710.47, 710.47), "tanh": lambda: exponent_argument(-22, 22),
              "log1p": lambda: positive() - 1 if rng.random() < 0.5 else any_size(rng, -60, 60, False),
              "atan": lambda: any_size(rng, -30, 62) if rng.random() < 0.3 else any_size(rng, -6, 6),
              "cbrt": lambda: any_size(rng) if rng.random() < 0.9 else from_bits(rng.randint(1, 2 ** 52))}
    for hard in closest_to_quarter_turns() if name in ("sin", "cos", "tan") else ():
        yield (hard,)
    for _ in range(count):
        if name in single: yield (single[name](),)
        elif name in ("ln", "log2", "log10"): yield (positive(),)
        elif name in ("sin", "cos", "tan"): yield (angle_argument(),)
        elif name in ("asin", "acos"): yield (unit(),)
        elif name == "pow": yield power_arguments()
        else:
            x = any_size(rng)
            if rng.random() < 0.8: yield x, x * rng.choice((-1, 1)) * 2.0 ** rng.uniform(-8, 8)
            else: yield x, any_size(rng)


def build(folder, *flags):
    """The path of a native library with every function as m_NAME."""
    folder = Path(folder)
    source = folder / "accuracy.crk"
    source.write_text(program(), encoding="utf-8")
    subprocess.run([sys.executable, str(ROOT / "crank"), "build", str(source), "--target", "native", "--release",
                    "--native-artifact", "shared", "-o", str(folder / "library"), *flags],
                   check=True, stdout=subprocess.DEVNULL)
    return next(path for path in (folder / "library").iterdir() if path.suffix in {".so", ".dylib", ".dll"})


def functions_of(library):
    functions = {}
    for name in ONE_ARGUMENT + TWO_ARGUMENTS:
        function = functions[name] = getattr(library, f"m_{name}")
        function.restype = ctypes.c_double
        function.argtypes = [ctypes.c_double] * (2 if name in TWO_ARGUMENTS else 1)
    return functions


def measure(name, function, count, seed):
    """The largest error in ulp, its arguments and the number of arguments."""
    rng, worst, where, tried = random.Random(f"{name} {seed}"), 0.0, None, 0
    for values in arguments(name, rng, count):
        if not all(map(math.isfinite, values)) or 0.0 in values[:1]: continue
        exact = REFERENCE[name](*map(D, values))
        found = error(function(*values), exact)
        tried += 1
        if found > worst: worst, where = found, values
    return worst, where, tried


# Arguments of the fixed table beside a few random ones: near a multiple of
# pi / 2, near 1, at the limits of the range, subnormal.
HARD = {
    "exp": (709.782712893384, -745.1332191019411, -708.5, 1e-9), "exp2": (1023.9999999999999, -1073.5, -1022.5),
    "expm1": (1e-10, -0.004, 709.782712893384), "ln": (0.9999999999999999, 1.0000000000000002, 5e-324, 1.7976931348623157e308),
    "log2": (0.9999999999999999, 3e-320), "log10": (1.0000000000000002, 1e23), "log1p": (-0.9999999999999999, 1e-10, 0.004),
    "sin": (3.141592653589793, 5.319372648326541e255, 1e22, 1.7976931348623157e308, 65535.99, 65536.01),
    "cos": (1.5707963267948966, 5.319372648326541e255, -1e22), "tan": (1.5707963267948966, 5.319372648326541e255, 1e22),
    "asin": (0.9999999999999999, 1e-7), "acos": (0.9999999999999999, -0.9999999999999999, 1e-9), "atan": (1e-7, 1e15),
    "sinh": (710.4758600739439, 1e-7), "cosh": (710.4758600739439, 1e-7), "tanh": (21.9, 1e-7), "cbrt": (5e-324, 0.1),
    "pow": ((1.0000000000000002, 3e18), (0.5, -1023.5), (2.0, -1074.0), (-3.0, 33.0), (10.0, 308.0), (1e-300, 1.07)),
    "atan2": ((1e-300, 1e300), (-3.0, -4.0), (5e-324, 1e-323), (1e308, 1e307)),
    "hypot": ((5e-324, 5e-324), (1e308, 1e308), (3e-310, 4e-310), (1.0, 1e-9)),
}


def rows(functions, seed):
    for name in REFERENCE:
        chosen = [value if isinstance(value, tuple) else (value,) for value in HARD[name]]
        rng = random.Random(seed)
        kinds = arguments(name, rng, 5)
        if name in ("sin", "cos", "tan"): kinds = list(kinds)[-5:]
        chosen += [values for values in kinds if values[0]]
        operation = "".join(part.capitalize() for part in name.split("_"))
        for values in chosen:
            x, y = (*values, 0.0)[:2]
            words = (struct.unpack("<Q", struct.pack("<d", value))[0] for value in (x, y, functions[name](*values)))
            print("    Row { op: Op.%s, x: 0x%x, y: 0x%x, want: 0x%x }," % (operation, *words))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--samples", type=int, default=20000)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--only", nargs="*", choices=REFERENCE, default=list(REFERENCE))
    parser.add_argument("--rows", action="store_true")
    options = parser.parse_args()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        functions = functions_of(ctypes.CDLL(str(build(folder))))
        if options.rows: return rows(functions, options.seed)
        for name in options.only:
            worst, where, tried = measure(name, functions[name], options.samples, options.seed)
            print(f"{name:6} {worst:.4f} ulp at {', '.join(map(repr, where or ()))} ({tried} arguments)", flush=True)


if __name__ == "__main__":
    main()
