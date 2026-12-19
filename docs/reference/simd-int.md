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
