# Elementary functions (`core:math`)

`core:math` has the functions of `f64` that other languages take from the C
library: powers, logarithms, trigonometry and rounding. They are written in
Crank with `+ - * /` and `float.sqrt`, so the interpreter, native C, Clang Wasm
and Direct Wasm give the same bits, on x86-64 and on ARM64. Nothing allocates,
nothing traps, and a `--no-trap` build accepts every function. A program that
does not import the module contains none of it.

```crk test
import "core:math"

fn distance(x: f64, y: f64) -> f64 { return math.hypot(x, y) }

test "angles, powers and rounding" {
    assert_equal(distance(3.0, 4.0), 5.0)
    assert_equal(math.pow(10.0, 3.0), 1000.0)
    assert_equal(math.log2(1024.0), 10.0)
    assert_equal(math.atan2(1.0, 1.0), math.pi() / 4.0)
    assert_equal(math.floor(-2.5), -3.0)
    assert_equal(math.round(2.5), 3.0)
    assert(math.abs(math.sin(math.pi())) < 0.000000000000001)
}
```

`math.sin(math.pi())` is not zero, because `math.pi()` is the `f64` next to pi
and not pi; the result is the distance between the two.

The constants are functions, since a constant of the language is never a float
(E705): `pi`, `tau`, `half_pi`, `e`, `sqrt_2`, `ln_2`, `ln_10`, `log2_e`,
`log10_e`, `infinity` and `nan`. They compile to the literal.

## Functions and special values

In all of them a NaN argument gives NaN unless the table says otherwise, and a
result too large for an `f64` is an infinity. The sign and payload of a NaN are
unspecified. "Keeps zero" means that `0.0` gives `0.0` and `-0.0` gives `-0.0`.

| Call | Special values |
| --- | --- |
| `abs(x)`, `copysign(x, sign)` | only change the sign bit |
| `min(a, b)`, `max(a, b)` | NaN if either is NaN; `-0.0` is below `0.0` |
| `floor(x)`, `ceil(x)`, `trunc(x)` | exact; keep zero and infinities; `ceil(-0.5)` is `-0.0` |
| `round(x)`, `round_ties_even(x)` | exact; a half goes away from zero, or to the even neighbour |
| `fmod(x, y)` | exact, with the sign of `x`; NaN for an infinite `x` or `y == 0`; `x` for an infinite `y` |
| `exp(x)`, `exp2(x)` | 0.0 at `-infinity`; small results are rounded once, also below 2^-1022 |
| `expm1(x)` | `exp(x) - 1` without loss near zero; keeps zero; -1.0 at `-infinity` |
| `ln(x)`, `log2(x)`, `log10(x)` | `-infinity` at both zeros, NaN below zero, `infinity` at `infinity` |
| `log1p(x)` | `ln(1 + x)` without loss near zero; keeps zero; `-infinity` at -1.0, NaN below |
| `pow(x, y)` | 1.0 if `y` is zero or `x` is 1.0, even beside NaN; 1.0 for `pow(-1.0, infinity)`; NaN for a finite `x` below zero and a `y` that is not whole; for a zero or infinite `x`, the sign of `x` stays if `y` is odd |
| `cbrt(x)` | keeps zero and infinities; exact for cubes |
| `hypot(x, y)` | no overflow on the way; `infinity` if either is infinite, even beside NaN |
| `sin(x)`, `cos(x)`, `tan(x)` | radians, every finite `x`; NaN for infinities; `sin` and `tan` keep zero |
| `asin(x)`, `acos(x)` | NaN outside -1.0 to 1.0; `asin` keeps zero |
| `atan(x)` | keeps zero; half pi with the sign of `x` at the infinities |
| `atan2(y, x)` | the angle of the point (x, y), with the sign of `y`; a zero `y` gives 0 for a positive `x` or `0.0`, and pi for a negative `x` or `-0.0`; two infinities count as a diagonal |
| `sinh(x)`, `cosh(x)`, `tanh(x)` | `sinh` and `tanh` keep zero; `tanh` is 1.0 and -1.0 at the infinities |

An `f32` goes through `f64`. The error is then at most 0.5001 units in the last
place of the `f32`, and the bits are still the same everywhere:

```crk test
import "core:math"

fn narrow_sine(x: f32) -> f32 { return math.sin(x as f64) as f32 }

test "f32 through f64" {
    let x: f32 = 0.5
    let want: f32 = 0.47942555
    assert_equal(narrow_sine(x), want)
}
```

## Accuracy

The largest error found, in units in the last place (ulp) of the exact result.
A perfectly rounded function would have 0.5. **Measured, not proven**: another
argument may do worse.

| Functions | Largest error |
| --- | ---: |
| `ln`, `log2`, `log10`, `log1p` | 0.500 |
| `sin`, `cos`, `asin`, `acos`, `atan`, `atan2`, `tanh`, `cbrt`, `hypot` | 0.501 |
| `tan` | 0.502 |
| `pow`, `sinh` | 0.505 |
| `exp`, `exp2` | 0.507 |
| `expm1`, `cosh` | 0.508 |

Each function was tried with about 80,000 arguments against a reference of 60
digits, computed with Python's `decimal`: uniform ones, all sizes, neighbours
of 1 for logarithms, the limits of overflow and underflow, neighbours of
multiples of pi / 2, and for each exponent the `f64` closest to such a
multiple. Repeat it with `python3 tools/checks/math_accuracy.py --samples 60000`,
and with `--samples 20000 --seed 2`.

Tests: `tests/pass/math.crk` compares 162 results and the special values bit for
bit on the four backends; `tests/test_core_math.py` checks these results and
some random ones against the reference.

## Cost

Instructions for one call in a native release build on x86-64, beside glibc
2.39, whose errors are larger and whose bits differ from those of other
libraries. Some of its functions use a fused multiply-add on this machine;
Crank never does, because the results would then depend on the processor.

| Function, arguments | `core:math` | glibc |
| --- | ---: | ---: |
| `exp`, -20 to 20 | 68 | 57 |
| `ln`, 0.1 to 100 | 141 | 53 |
| `pow`, 0.1 to 10 and 0.1 to 10 | 302 | 129 |
| `sin`, -10 to 10 | 163 | 91 |
| `sin`, 10^6 to 10^9 | 253 | 321 |
| `tan`, -10 to 10 | 297 | 98 |
| `atan2`, -5 to 5 | 203 | 149 |
| `asin`, -1 to 1 | 254 | 66 |
| `tanh`, -3 to 3 | 184 | 116 |
| `cbrt`, -50 to 50 | 102 | 138 |
| `hypot`, -5 to 5 | 105 | 52 |
| `floor`, -50 to 50 | 20 | 2 |

## Method and sources

Each function takes a multiple of a table step away from its argument, sums a
short Taylor series of the rest and adds the table entry. The numbers that
decide the last bit are kept as two `f64`, so only the last addition rounds.

- Sums and products in two parts: Dekker, "A floating-point technique for
  extending the available precision", 1971; Knuth, *The Art of Computer
  Programming*, volume 2, section 4.2.2.
- Tables for exponentials and logarithms: Tang, "Table-driven implementation of
  the exponential function" (1989) and "of the logarithm function" (1990) "in
  IEEE floating-point arithmetic".
- Large angles: Cody and Waite, *Software Manual for the Elementary Functions*,
  1980, below 2^16; Payne and Hanek, "Radian reduction for trigonometric
  functions", 1983, above it. So `sin(1e300)` is as accurate as `sin(1.0)`.
- Special values: IEEE 754-2019, section 9.2.

No code or coefficient comes from another math library. The coefficients are
those of the Taylor series, but for the first guess of `cbrt`, a parabola fitted
for this module, and `tools/gen_math_tables.py` computes the tables
in `core/math_tables.crk` with integers.
