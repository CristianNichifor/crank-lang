# Floating-point vectors

Use `core:simd_float` with `base:simd` for four or eight `f32` lanes or two or four `f64`
lanes. Binary operations require matching vector shapes. Each lane uses
its scalar precision, including intermediate arithmetic results. All
operations use fixed storage and require no allocator.

```crk test
import "base:simd"
import "core:simd_float" as vf

test "sum of squared differences" {
    let a = simd.from_array([4]f32 { 4.0, 3.0, 1.0, 1.0 })
    let delta = vf.sub(a, simd.splat(f32, 4, 1.0))
    assert_equal(vf.dot(delta, delta), 13.0)
    assert_equal(vf.reduce_mul(a), 12.0)
}
```

| Call | Result |
| --- | --- |
| `add(a, b)`, `sub(a, b)`, `mul(a, b)`, `div(a, b)` | Apply the corresponding scalar operation per lane. Division by zero follows IEEE floating-point rules. |
| `square_root(a)` | Per-lane `float.sqrt`. Negative values give NaN and negative zero stays negative zero. |
| `abs(a)` | Clear only the sign bit, preserving any NaN payload. |
| `min(a, b)`, `max(a, b)` | Propagate NaN from either operand. For opposite signed zeros, choose negative zero for the minimum and positive zero for the maximum. |
| `select_less(a, b)` | Copy the bits of `b` where `b < a`. Keep `a` on ties and unordered comparisons. |
| `reduce_add(a)` | Return `(a0 + a1) + (a2 + a3)` for four lanes or `a0 + a1` for two, without an initial positive zero. |
| `reduce_mul(a)` | Return `(a0 * a1) * (a2 * a3)` for four lanes or `a0 * a1` for two. |
| `dot(a, b)` | Multiply corresponding lanes and apply `reduce_add` to the rounded products. |
| `reduce_min(a)`, `reduce_max(a)` | Return the minimum or maximum across all lanes with the same NaN and signed-zero rules. |

For eight lanes, `reduce_add` and `reduce_mul` apply the four-lane
rule to each half, then combine the two rounded results once. The same
order applies to the addition in `dot`.

The sign and payload of a computed NaN are unspecified. Integer vector
arguments fail the floating-point bound (E223). Mismatched vector shapes
give conflicting inferred arguments (E361). Generic callers can require
`T: simd_float.Lane` to use all these operations.

## Native floating-point SIMD

Hosted `--target native` builds on x86-64 and AArch64 use Clang vectors for `add`, `sub`, `mul`, `div`, `min`, `max`,
`select_less`, `abs`, `square_root`, whole-vector `==` and `!=`, and the
[mask operations](simd-mask.md) `equal`, `less`, `less_equal` and `select`.
Each arithmetic operation rounds at the original lane precision.
Fast math and multiply-add contraction remain disabled. Signed zeros
compare equal and comparisons with NaN are unordered.

Vector `min` and `max` use the sign bit to order opposite signed zeros.
If either input is NaN, that lane returns a quiet NaN. The vector
`select_less` keeps the left operand bits for ties and NaNs.
`abs` uses an integer mask to clear the sign bit, even on signaling NaNs.
`square_root` falls back to scalar lanes when Clang lacks
`__builtin_elementwise_sqrt`.

For four `f32` lanes, `reduce_add` computes `a[0] + a[1]` and
`a[2] + a[3]` in parallel, then adds the two rounded sums.
`reduce_mul` uses the same grouping for multiplication. Four-lane
`reduce_min` and `reduce_max` compare adjacent pairs in parallel and combine
the results with the same NaN and signed-zero rules. Two-lane `f64`
reductions use scalar operations.
Clang may also scalarize vector operations. See the
[build options](simd-int.md#native-integer-simd) for target restrictions
and object cache behavior.

The [checksum workload](../../benchmarks/simd-float/main.crk) computes a
two-lane dot product per round. Round `i` contributes `i`, starting at one,
so 64 rounds give 2080. The loop uses a runtime round count in the u32
range and an exact u64 accumulator across rounds.

```sh
./crank test benchmarks/simd-float/main.crk --backend all
python3 tools/profiling/wasm_instruction_profile.py benchmarks/simd-float/main.crk --function verify --rounds 0 64 --engine direct
```
