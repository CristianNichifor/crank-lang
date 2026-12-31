# Lane masks for SIMD vectors

Import `core:simd_mask` alongside `base:simd` to compare and select
individual lanes of any [supported vector shape](../../SPEC.md#explicit-simd).
The helpers use fixed-size arrays and packed integer masks. They allocate
no storage on the heap and require no hardware SIMD feature.

```crk test
import "base:simd"
import "core:simd_mask"

test "replace negative lanes with zero" {
    let source = simd.from_array([4]i32 { -3, 5, -7, 0 })
    let zeros = simd.splat(i32, 4, 0)
    let negative = simd_mask.less(source, zeros)
    assert_equal(simd_mask.bitmask(negative), 5)
    assert_equal(simd_mask.count(negative), 2)
    assert(simd_mask.any(negative))
    assert(!simd_mask.all(negative))
    let result = simd_mask.select(negative, zeros, source)
    assert_equal(simd.to_array(result), [4]i32 { 0, 5, 0, 0 })
}
```

- `equal(a, b)`, `less(a, b)` and `less_equal(a, b)` compare corresponding
  lanes using the scalar rules. A comparison involving NaN gives false.
  Signed zeros compare equal. Ordinary vector `==` still gives one boolean.
- The result is a `simd_mask.Mask(V)` where `V` is the complete vector type,
  including the scalar type and lane count. A mask for four signed integers
  cannot select four unsigned integers.
- `bitmask(mask)` packs lane zero into the low bit of a `u32` and lane
  `i` into bit `i`. All helpers ignore bits above the last lane, including
  when a caller constructs the record directly from its `bits` field.
  A 256-bit byte vector uses all 32 bits, including bit 31.
- `bit_and(a, b)`, `bit_or(a, b)` and `bit_xor(a, b)` combine two masks
  of the same vector type. A result lane is true if both inputs, at least
  one input, or exactly one input are true, respectively.
- `bit_not(mask)` flips the active lanes. It also flips false results from
  unordered float comparisons, so `bit_not(less(a, b))` includes NaN lanes.
  All four operations return masks with every unused bit cleared.
- `first(mask)` returns the lowest true lane index as a `usize`. When no
  lane matches, it returns the number of lanes. Check the result before
  using it as an index.
- `count(mask)` returns the number of true lanes as a `usize`.
  `any(mask)` and `all(mask)` test whether at least one or every lane is true.
- `select(mask, a, b)` copies each true lane from `a` and each false lane
  from `b`, preserving NaN payloads and signed zeros. Both vectors are
  evaluated before the call.

Hosted native builds on x86-64 and AArch64 use packed comparisons and
`select` for integer and floating-point vectors by default. See the
[build options](simd-int.md#native-integer-simd) for scalar lowering. Selection blends the lane bits directly, including the payload
and sign of a signaling NaN.

For `u8` and `i8` comparisons, Clang can pack 16 results at a time. On
x86-64, SSE2 extracts the high bit of each comparison byte. On little-endian
AArch64, NEON pairs lanes eight positions apart and sums their distinct
bit weights. Other configurations can extract each bit separately. A
32-lane comparison puts the second block in bits 16 through 31.

When a byte mask is used only in `simd_mask.count(simd_mask.equal(a, b))`,
native Clang builds can sum the matching lanes directly. This preserves
the left-to-right snapshots of both operands. Naming the mask separately
still allows inspecting or reusing its bits. The [record scan
trial](../../benchmarks/simd-scan/README.md#newline-counts-and-split-checksums)
compares both paths.

The [mask benchmark](../../benchmarks/simd-mask/main.crk) counts newlines
with a packed mask and hexadecimal digits with combined comparisons.
Run it on all four backends and collect the Direct Wasm instruction
counts from the repository root.

```sh
./crank test benchmarks/simd-mask/main.crk --backend all
python3 tools/profiling/wasm_instruction_profile.py benchmarks/simd-mask/main.crk --function verify --rounds 0 64 --engine direct
python3 tools/profiling/wasm_instruction_profile.py benchmarks/simd-mask/main.crk --function verify_hex --rounds 0 64 --engine direct
```
