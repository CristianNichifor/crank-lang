# Wrapping arithmetic on integer vectors

Import `core:simd_int` alongside `base:simd`. Both arguments must have the
same [integer vector shape](../../SPEC.md#explicit-simd-experimental-first-slice).
The result has that shape too. Each lane wraps independently modulo
2 raised to the lane width. Signed lanes interpret the low bits as a
two's complement value.

| Function | Lane result |
| --- | --- |
| `simd.wrapping_add(a, b)` | Sum |
| `simd_int.wrapping_sub(a, b)` | First lane value minus the corresponding second value |
| `simd_int.wrapping_mul(a, b)` | Product |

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

Subtraction and multiplication use ordinary Crank loops over fixed-size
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

On an x86-64 or AArch64 host, select Clang vector operations for a hosted
native build with `--native-simd`. For example, this program prints `1143174`.

```sh
./crank build benchmarks/simd-int/main.crk --target native --native-simd --release -o outputs/simd-int
outputs/simd-int/program
```

The option covers the three wrapping operations above, whole-vector
`==` and `!=`, and the [mask comparisons](simd-mask.md) `equal`, `less` and
`less_equal` on all eight 128-bit integer shapes. Mask comparisons use
the signedness of the lane type and pack lane zero into the low bit.
The option preserves the aggregate ABI, lane order and overflow rules.
Clang can scalarize operations. Whole-vector comparisons use scalar
code when Clang lacks vector reduction support.
The same flag selects [floating-point operations](simd-float.md#native-floating-point-simd).
Measure your workload before enabling it.

Omit the flag for the default scalar lowering. The option requires
`--target native` and the hosted profile, and excludes `--emit c`.
It works in debug and release builds. The compile flags in `build.json`
record `-DUNI_NATIVE_SIMD=1` when selected. Both modes can reuse the same
output directory because their object cache keys are distinct.
