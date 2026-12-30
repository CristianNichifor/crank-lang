# Integer native SIMD code-generation probe

The probe compares four variants of `simd.wrapping_add` across eight
integer shapes. All compile the same Crank fixture and retain the 16-byte
aligned aggregate ABI.

- `scalar` uses normal compiler settings.
- `narrow` uses the internal `CBackend(..., experimental_narrow_add=True)`
  option for 8- and 16-bit lanes. It requires uncached emission.
- `through32` combines the narrow option with `experimental_add32=True`.
  This independent option selects i32 and u32 wrapping addition in both
  `CBackend` and the internal hosted native build. It has its own cache flag.
- `vector` also enables `experimental_add64=True`. This internal option
  selects i64 and u64 separately from the other widths, with a distinct
  object cache flag. It stays off by default. Both measured targets spend
  more instructions on these 64-bit aggregate wrappers than on scalar code.

Clang uses unsigned `vector_size(16)` lanes and byte copies at the storage
boundary. The generated C keeps the scalar path for Wasm and other compilers.

From the repository root, with Clang and LLVM objdump on `PATH`:

```sh
python3 tools/checks/simd_native_probe/run.py
```

The command writes the emitted C sources, object files, disassemblies,
sanitized host executables and `report.json` below
`outputs/simd-native-probe`. It compiles at `-O2`, requires a width-correct
hardware vector add in each explicitly vectorized function, and runs an independent
unsigned arithmetic oracle for 256 runtime input cases per shape on all four
variants with UBSan enabled. The aggregate ABI wrappers expose instruction
counts independently of the scalar-slice host exports used for runtime tests.

Cross-compile and inspect code generation for arm64, without executing the
result:

```sh
python3 tools/checks/simd_native_probe/run.py \
  --target aarch64-linux-gnu --output outputs/simd-native-probe-arm64
```

Clang 22.1.8 on Linux x86-64 and cross-compilation for `aarch64-linux-gnu`
produced these counts for both signed and unsigned lanes. The arm64 numbers
cover disassembly only.

| Target | Lane bits | Scalar | Narrow | Through 32 | Vector |
| --- | ---: | ---: | ---: | ---: | ---: |
| x86-64 | 8 | 55 | 11 | 11 | 11 |
| x86-64 | 16 | 30 | 11 | 11 | 11 |
| x86-64 | 32 | 14 | 14 | 11 | 11 |
| x86-64 | 64 | 3 | 3 | 3 | 11 |
| arm64 | 8 | 99 | 8 | 8 | 8 |
| arm64 | 16 | 40 | 8 | 8 | 8 |
| arm64 | 32 | 19 | 19 | 8 | 8 |
| arm64 | 64 | 3 | 3 | 3 | 8 |

The recorded instruction counts are static function-body counts, including
aggregate ABI register transfers and excluding nop padding. They are useful
for identifying lowering differences, but hardware latency, throughput and
end-to-end application performance require separate measurements.

The [native build option](../../../docs/reference/simd-int.md#native-integer-simd)
selects all the integer operations covered here. The probes keep separate
controls to measure each group. Default builds retain scalar lowering.
Wasm compiler flags and instruction prices are unchanged.

## Integer equality

The separate internal option `experimental_narrow_compare=True` selects
Clang vector comparison for `==` and `!=` on i8, u8, i16 and u16 vectors.
The independent option `experimental_wide_compare=True` selects i32, u32,
i64 and u64. Each true comparison lane contains all ones. Reducing the mask by bitwise
AND tests whether every lane matched. The hosted native build records
each option separately from addition in its object cache and build facts.

```sh
python3 tools/checks/simd_native_probe/compare.py
python3 tools/checks/simd_native_probe/compare.py --target aarch64-linux-gnu
```

The host probe runs both builds with UBSan, comparing equal inputs and
each of 128 single-bit changes per shape through the scalar-slice exports.
It also checks for vector comparisons in the aggregate equality wrappers.
Clang 22.1.8 at `-O2` gave the static instruction counts below. The arm64
run covers disassembly only.

| Target | Mode | i8 | u8 | i16 | u16 | i32, u32 | i64, u64 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| x86-64 | Scalar | 49 | 14 | 25 | 14 | 6 | 6 |
| x86-64 | Vector | 12 | 12 | 12 | 12 | 12 | 12 |
| arm64 | Scalar | 16 | 12 | 17 | 12 | 4 | 4 |
| arm64 | Vector | 11 | 11 | 11 | 11 | 11 | 11 |

On x86-64, LLVM can compare bytes to test all 16-bit lanes or compare
32-bit halves to test all 64-bit lanes. The runtime checks exercise every
bit of every lane. For both targets, the scalar wrappers use fewer
instructions for 32- and 64-bit lanes. Wide comparison stays opt-in.

## Mask operations and pairwise addition

```sh
python3 tools/checks/simd_native_probe/masks.py
python3 tools/checks/simd_native_probe/masks.py --target aarch64-linux-musl
```

The probe inspects the individual `core:simd_mask` specializations for
`equal`, `less`, `less_equal` and `select` at every integer and floating-point
shape. For `simd_float.reduce_add` on four `f32` lanes it checks for a
packed addition and the final scalar sum. The probe disables inlining and
automatic vectorization so each
instruction can be attributed to the bundled operation. The x86-64 check
allows the SSE2 sequences that implement 64-bit lane comparisons using
packed 32-bit halves. Byte comparisons must also pack their bits in the
same function using `pmovmskb` on x86-64 or a halfword `addv` reduction on
little-endian arm64. The scalar build checks for the absence of the packed
comparison independently of the packing instruction.

The independent C oracle exhausts the active mask values, sets unused bits,
checks comparisons at signed minima and across the unsigned high bit, and
compares selected lanes bit for bit, including NaNs and signed zeros.
A cancellation case distinguishes the adjacent pairs from a left fold.
The local probe
uses UBSan. The arm64 runner links and executes the same objects it
inspects.

## Subtraction and multiplication

The internal hosted native option `experimental_simd_int=True` selects
Clang vectors for the bundled `core:simd_int` specializations of
`wrapping_sub` and `wrapping_mul`. The two by-value inputs retain the
aggregate ABI. The vector body copies the bits into unsigned lanes, so
signed inputs wrap without signed C overflow. Wasm and other compilers
keep the ordinary Crank body. The option has a separate object cache key.

```sh
python3 tools/checks/simd_native_probe/arithmetic.py
python3 tools/checks/simd_native_probe/arithmetic.py --target aarch64-linux-gnu
```

The probe substitutes each core call in the addition fixture while
retaining its export names. It checks all eight shapes against an
independent unsigned C oracle with UBSan on the host. A second build
disables inlining and automatic vectorization so the probe can verify
the instructions in each signed and unsigned specialization. It rejects
packed arithmetic in scalar builds, requires packed instructions in the
opt-in builds and checks for two scalar multiplies in each opt-in
AArch64 64-bit multiplication specialization. A differential executable
calls both modes and compares them lane by lane with the oracle. The
inputs rotate extrema, borrows across half-lanes and multiplication
cross terms through each lane alongside deterministic generated cases.

The table shows scalar and vector aggregate wrapper instruction counts
with Clang 22.1.8 at `-O2`. The probe writes these counts and the
per-specialization disassembly results to `arithmetic-report.json`.

| Target | Operation | 8-bit | 16-bit | 32-bit | 64-bit |
| --- | --- | ---: | ---: | ---: | ---: |
| x86-64 | Subtract | 68 / 11 | 37 / 11 | 15 / 11 | 5 / 11 |
| x86-64 | Multiply | 108 / 18 | 43 / 11 | 15 / 16 | 5 / 20 |
| arm64 | Subtract | 110 / 8 | 49 / 8 | 19 / 8 | 3 / 8 |
| arm64 | Multiply | 110 / 8 | 49 / 8 | 19 / 8 | 3 / 3 |

Baseline x86-64 synthesizes several products with multiple packed
multiplies. Arm64 uses two scalar multiplies for 64-bit lanes. The
64-bit subtraction wrappers grow on both targets, and 32- and 64-bit
multiplication wrappers grow on x86-64. The option stays off by default.

## Arm64 execution under QEMU

Run the following command on Linux with Clang, LLVM objdump, Zig, Node,
and either `qemu-aarch64-static` or `qemu-aarch64` on `PATH`. Use
`--qemu PATH` for a separate emulator binary.

```sh
python3 tools/checks/simd_native_probe/arm64.py
```

The runner first checks `corners.crk` on the four standard backends.
It then runs the same test under emulation with scalar and opt-in
AArch64 code. Cases include integer extrema, signed minimum times
minus one, unsigned wrap and a mismatch in the last lane.

The floating-point fixture checks rounding, NaNs, signed zeros, subnormals,
selection and extrema on both lane widths. The runner executes scalar and
vector builds at `-O0` and `-O2` under QEMU. With automatic vectorization
disabled it inspects each unoptimized specialization before linking the C
runtime. Both lane widths must use packed arithmetic, square root, absolute
value and comparison-based selection. Each minimum and maximum must perform
a second packed blend for unordered inputs. The same operations in the
scalar build must stay scalar. These checks require a Zig toolchain with
the Clang elementwise square root builtin.

The runner also cross-compiles all eight integer shapes in both modes
for addition, subtraction, multiplication, comparison and mask operations.
It verifies the instructions in the slice exports for the arithmetic
and whole-vector comparisons and in the bundled arithmetic and mask
specializations. It links the inspected objects with Zig's static musl
toolchain. Each arithmetic operation checks 256 runtime input pairs
per shape. Subtraction and multiplication also run the differential
executable with both inspected specialization objects.
Comparisons check equality and each of 128 single-bit differences.
A guest must exit successfully and print a completion marker.
Results and disassemblies are under
`outputs/simd-native-probe/arm64-execution/`.

Clang 22.1.8, Zig 0.17.1 and QEMU 8.2.2 passed these checks on Linux
x86-64. The opt-in 64-bit multiplication used scalar instructions.
Emulation verifies functional behavior. Native arm64 timing, hardware
execution and sanitizer coverage remain open.
