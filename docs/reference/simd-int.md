# Wrapping and saturating arithmetic on integer vectors

Import `core:simd_int` alongside `base:simd`. Both arguments must have the
same [integer vector shape](../../SPEC.md#explicit-simd).
The result has that shape too. Each wrapping operation works independently modulo
2 raised to the lane width. Signed lanes interpret the low bits as a
two's complement value.

| Function | Lane result |
| --- | --- |
| `simd.wrapping_add(a, b)` | Sum |
| `simd_int.wrapping_sub(a, b)` | First lane value minus the corresponding second value |
| `simd_int.wrapping_mul(a, b)` | Product |
| `simd_int.saturating_add(a, b)` | Sum clamped to the lane range |
| `simd_int.saturating_sub(a, b)` | Difference clamped to the lane range |
| `simd_int.saturating_mul(a, b)` | Product clamped to the lane range |

For a vector of 16 or 32 unsigned bytes, `simd_int.sum_bytes(a)`
returns a `u64`. It widens before summing. The maximum sum for 32 lanes
is 8,160. Use [checked slice loads](simd-slice.md) for a complete block
and handle any remaining bytes separately.

For example, adding 10 to an unsigned byte with value 250 gives 255
with `saturating_add` and 4 with `wrapping_add`. The [audio sample
test](../../tests/pass/simd-saturating.crk) also exercises signed limits.

```crk test
import "base:simd"
import "core:simd_int"

test "wrap at the signed 32-bit limits" {
    let a = simd.from_array([4]i32 { -2147483648, 0, 7, 2147483647 })
    let ones = simd.splat(i32, 4, 1)
    let diff = simd_int.wrapping_sub(a, ones)
    assert_equal(simd.extract(diff, 0), 2147483647)
    assert(simd.wrapping_add(diff, ones) == a)

    let product = simd_int.wrapping_mul(a, simd.splat(i32, 4, -1))
    assert_equal(simd.to_array(product), [4]i32 { -2147483648, 0, -7, -2147483647 })
}
```

The `simd_int` functions use ordinary Crank loops over fixed-size
array copies, with no heap allocation or hardware SIMD requirement.
The scalar integer operations reject floating-point lanes at compile
time (E380). Mixing signed and unsigned vectors in an inferred call
gives conflicting type arguments (E361).

The [checksum benchmark](../../benchmarks/simd-int/main.crk) updates
eight 16-bit sequences using different offsets and factors. Each
round subtracts the offset, then multiplies by the factor. The final
weighted sum uses weights one through eight in lane order.

```sh
./crank test benchmarks/simd-int/main.crk --backend all
python3 tools/profiling/wasm_instruction_profile.py benchmarks/simd-int/main.crk --function verify --rounds 0 64 --engine direct
```

## Native integer SIMD

Hosted native builds on x86-64 and AArch64 use Clang vectors by default.
This program prints `1143174`.

```sh
./crank build benchmarks/simd-int/main.crk --target native --release -o outputs/simd-int
outputs/simd-int/program
```

Clang uses vector saturating addition and subtraction when its corresponding
elementwise builtins are available. Saturating multiplication uses the portable loop.
Native SIMD lowering also covers the three wrapping operations above, whole-vector
`==` and `!=`, and the [mask operations](simd-mask.md) `equal`, `less`,
`less_equal` and `select` on 128-bit integer shapes and their 256-bit counterparts. Mask
comparisons use the signedness of the lane type and pack lane zero into
the low bit.
Vector lowering preserves the aggregate ABI, lane order and overflow rules.
Clang can scalarize operations. Whole-vector comparisons use scalar
code when Clang lacks vector reduction support.
It also covers [floating-point operations](simd-float.md#native-floating-point-simd).

Use `--scalar` or `--no-native-simd` to select scalar lowering.
`--native-simd` explicitly requests vector lowering and requires a hosted
`--target native` build on x86-64 or AArch64 without `--emit c`.
Both modes work in debug and release builds and can share an output
directory because their native object cache keys are distinct.
The compile flags in `build.json` record `-DUNI_NATIVE_SIMD=1` when
the build emits native vectors or explicitly requests native SIMD.

## Direct Wasm SIMD

Hosted core modules built with `--target wasm --wasm-backend direct` use
standard SIMD128 for supported integer, floating-point and mask operations.
For 256-bit vectors, primitive operations such as wrapping addition use
two 128-bit blocks. Wide library arithmetic, reductions, mask comparisons
and selection keep their scalar lane loops. On 128-bit vectors,
saturating addition and subtraction use SIMD128 for 8- and 16-bit lanes.
Wider saturating operations and saturating multiplication use the portable loop.
A module that contains SIMD128 instructions declares the requirement in
`module.features.json`. Build with `--scalar` for engines without SIMD128.

Clang Wasm, WASI, component, dual native and Wasm builds, non-hosted
profiles, and C source emission use scalar lowering. The `crank run` and
`crank test` commands also use scalar lowering.
