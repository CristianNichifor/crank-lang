# Wider SIMD for Crank

Status: partly built.

- Built: [128-bit and 256-bit shapes](../../SPEC.md#explicit-simd),
  [checked slice loads and stores](../reference/simd-slice.md), first-match
  masks and widening byte sums.
- Not built: 512-bit vectors or dedicated AVX2 and AVX-512 paths.
  [Numerics S4](numerics-design.md#7-simd) proposed the 256-bit extension.

## Recommendation

Keep the source lane count independent of CPU features. The implementation
uses scalar lanes or 128-bit blocks for wide operations. A 256-bit value
does not require AVX2. Test the benefits of each lowering before considering
a target-specific path or the wider shapes in batch 3.

The [native probe](../../tools/checks/simd_native_probe/README.md)
counted 55 instructions in the scalar x64 byte-add wrapper and 11 in the
vector wrapper. For 64-bit lanes the counts were 3 and 11. These are
static counts including ABI transfers. Neither result predicts the
throughput of a wider loop. The [Wasm application report](../reports/wasm-hosts.md)
also identifies work that vector width alone cannot fix, including copies
and call overhead.

## Batch 1. Measure usable 128-bit operations

The [ASCII scan experiment](../../benchmarks/simd-scan/README.md) compares
the current word scan, 128 bits, 256 bits and four grouped 128-bit loads.
It covers moving stop positions on a short input and sustained scans at
five alignments. Separate record kernels count newlines and sum comma
positions. The grouped control uses existing instructions.

For application qualification, start with two independent applications. Compare today's implementation
with a plain scalar loop compiled with the usual optimizer, then one, two
and four independent 128-bit blocks. This separates loop unrolling from
instruction width. Include the cost of loading data and handling the tail.

| Workload | Operation | Correctness gate |
| --- | --- | --- |
| [Log parser](../../applications/log_summary/entry.crk) | Compare a block with the visible ASCII range and find the first failing lane | Match [visible_ascii_end](../../core/bytes.crk) for every byte, start offset, first invalid position and short tail |
| [Split-once](../../benchmarks/programs/split-once/main.crk) | Sum bytes using wider accumulators | Match the current checksum including long runs of 255 and empty fields |
| [Sort](../../benchmarks/programs/sort/main.crk) | Count newlines with the existing mask count | Match the scalar count on partial blocks and missing final newlines |

The slice module provides checked, unaligned full-block loads and stores. Check the
start against length before subtracting, then compare the remaining length
with the lane count. A failed store must leave the entire destination
unchanged. Evaluate arguments once. Start with a scalar tail and verify no
read or write past the slice. Measure the first-match mask helper and widening byte sum where the workload needs them.

## Batch 2. Qualify 256 bits

Use 32 bytes of storage, alignment 16 and the existing lane order. Preserve
the current layout of every 128-bit shape and keep E389 for vectors crossing
the C boundary, including through nested records. Exercise array stride,
record padding, buffer allocation, by-value parameters and return slots.

1. Centralize the admitted shapes in the frontend and module checks.
   Before relaxing E385, make every fixed-width native and Direct Wasm
   path reject unsupported widths or fall back to complete scalar lowering.
   Otherwise a single 16-byte operation can silently omit the upper lanes.
2. Keep [Mask](../../core/simd_mask.crk) and its bitmask result at 32 bits.
   For 32 byte lanes use all 32 bits without computing a shift by 32.
   Test zero, all lanes, lane 31, unused high bits on shorter shapes,
   complement, selection, count and equality across the two halves.
3. Establish interpreter and scalar backend agreement before packed lowering.
   On Direct Wasm emit two SIMD128 chunks at offsets 0 and 16. Preserve
   untouched chunks on replace and combine both halves for equality.
   Keep the existing feature marker and scalar opt-out. Clang Wasm remains
   a scalar reference. [Wasm SIMD guidance](https://emscripten.org/docs/porting/simd.html#optimization-considerations)
   describes the underlying width constraint.
4. Use the same portable split on native targets first. Compare optional
   wider native lowering only on CPUs supporting the exact instructions
   emitted. Record target flags, verify cache separation and inspect the
   binary. Preserve lane rounding, adjacent-pair arithmetic reductions,
   NaN handling and signed zero. Never contract multiply and add implicitly.

## Batch 3. Decide on 512 bits

Keep 512-bit vectors deferred. [Packed masks on #498](../../benchmarks/simd-scan/README.md#packed-byte-masks-on-498)
improved both record kernels at existing widths. [Direct counts on #507](../../benchmarks/simd-scan/README.md#direct-byte-counts-on-507)
then improved the same 256-bit count-only export over #506 by 2.441× on
x64 and 2.157× on ARM64. The x64 128-bit result was essentially unchanged.
Both revisions used the same logical widths and 16-byte blocks.

Within #507, the 256-bit materialized-mask kernels beat four grouped
128-bit blocks in all 15 cases per host for both record operations.
The grouped control still constructs a mask. A comparison of direct
counts would need a grouped version that also skips mask construction.
These kernel trials leave the real-application gate open. Require a
reproducible win over the best 256-bit version on a real workload before
expanding the language.

A 64-byte value would retain alignment 16. A 64-lane byte comparison
cannot fit in today's public 32-bit mask. Prefer a separate wide-mask
representation and explicit 64-bit extraction if a use justifies them.
Review generic callers and layout compatibility before adopting that API.
Do not truncate, change the existing mask silently or assume AVX-512
availability from the CPU architecture name.

## Evidence required for each decision

- Run the same corpus on interpreter, native, Clang Wasm and Direct Wasm.
  Cover first and last lanes, both sides of each 16-byte boundary, aliasing,
  zero length, exact ends, one-short slices and misaligned starts. Compare
  packed output against scalar output on every eligible target.
- Separate cache-resident and streaming inputs. Alternate candidate and
  baseline order within each host. Record paired ratios, median, p95,
  CPU time, bytes processed, output checks, code size and small-input costs.
  On Wasm also record frame bytes, copies, guest instructions and features.
- Compare x64 and ARM64 independently. Report missing hardware as unmeasured.
  Promote an optimized path only after repeated gains exceed same-version
  noise and the existing correctness, size and small-input gates pass.
  Keep a useful 128-bit improvement even if neither wider width wins.
