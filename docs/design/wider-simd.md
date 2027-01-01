# Wider SIMD for Crank

Status: partly built.

- Built: [128-bit and 256-bit shapes](../../SPEC.md#explicit-simd),
  [checked slice loads and stores](../reference/simd-slice.md), first-match
  masks and widening byte sums.
- Experimental: [64-byte scans](../../benchmarks/simd-scan/README.md#portable-64-byte-trial)
  built from two 256-bit values in private benchmark code.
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

### What the portable trial can decide

The [newline kernels](../../benchmarks/simd-wide/main.crk) and
[service scans](../../benchmarks/simd-scan/service.crk) each compare two
independent 32-byte loads with a private record holding the same halves.
Both consume the same bytes and handle the same tail. Compare the record
against the grouped control first. A tie can mean that the compiler already
eliminates the record. A win over a single 32-byte block alone may come
from unrolling. Inspect the linked code before attributing a gain to width.

The public [mask](../reference/simd-mask.md) stays a single `u32`. The
experiment widens each half to `u64` before shifting the high half by 32.
Bytes 0, 31, 32 and 63 map to those exact bits, regardless of host byte
order. Empty halves contribute zero. A count can add the two populations
without packing either mask. Single-bit tests check all 64 positions because
population counts alone cannot expose swapped halves.

Any future 64-byte vector would retain 16-byte alignment. Keep the existing
128/256 layouts and generic `Mask(V)` callers intact. Require a separate
wide mask and explicit 64-bit extraction before admitting 64 byte lanes.
Never truncate a wide result or widen the current return type implicitly.
The benchmark passes only slices and scalar results across the C boundary.

The native trial uses ordinary release flags on x64 and ARM64. Both permit
narrower instructions. Direct Wasm can use SIMD128 blocks while Clang Wasm
and the interpreter provide additional semantic checks. The timed results
apply only to the native host. CPU flags describe the runner. They cannot
establish that a particular instruction executed. Dedicated AVX-512 remains
unmeasured and would require separate CPU and OS feature checks.

### What the hosted trials found

The [#576 run](https://github.com/CristianNichifor/crank-lang/actions/runs/53207024670)
(`97514dd416`) and [#577 run](https://github.com/CristianNichifor/crank-lang/actions/runs/53209180395)
(`2051734b43`) used identical native kernel modules and identical application
executables across revisions within each architecture. Use `wide/wide.json`
and `app/log-summary.json` in the code artifacts. The top-level
`log-summary.json` is a separate smoke check.

Each ratio below is the median of 24 paired wall times, baseline divided by
the private 64-byte record. Above 1 favors the record. The newline rows
take the median of those ratios across five alignments at 4,194,307 bytes.
Both runs checked 452 inputs before timing the kernels on each host.

| Newline baseline | x64 #576 | x64 #577 | ARM64 #576 | ARM64 #577 |
| --- | ---: | ---: | ---: | ---: |
| Direct count, 256 | 1.070 | 1.071 | 1.165 | 1.145 |
| Direct count, grouped 256 | 0.831 | 0.831 | 1.000 | 0.994 |
| Packed mask, 256 | 1.413 | 1.414 | 1.187 | 1.094 |
| Packed mask, grouped 256 | 0.999 | 0.996 | 1.002 | 0.974 |

The apparent gain over one 256-bit load disappeared against two independent
loads. For direct counts on x64 the grouped loop was faster in both runs.
These measurements do not establish a benefit from a new vector type.

The original 47,809,597-byte streaming log was identical across runs.
Word/record was 0.898 and 0.896 on x64, 0.910 and 0.921 on ARM64.
The #577 coverage check found **zero of 799,185** service scans had
64 bytes remaining. That input measures fallback cost. The matched #577
messages below exercised the wider path while preserving service names
and expected reports.

| #577 log | Eligible / calls | Word / record x64 | Word / record ARM64 | Grouped / record x64 | Grouped / record ARM64 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Short | 0 / 65,467 | 0.909 | 0.926 | 1.000 | 1.000 |
| Mixed | 43,628 / 65,467 | 0.930 | 0.911 | 1.002 | 0.999 |
| Extended | 65,392 / 65,467 | 0.937 | 0.902 | 0.999 | 0.999 |

Eligibility means a full load fits. A short name can still end in the
first few lanes. A [second run on #579](../../benchmarks/simd-scan/application.md#repeated-comparison-on-matched-messages)
confirmed that both hosts favored words over the private record.
The same-binary control on these three cases stayed within 0.5% of 1 in both runs.
The record executable added 6,432 bytes on x64 and 8,064 bytes on ARM64
over words. Keep words for log-summary.

### Application decision

**Keep 512-bit vectors deferred.** The [first search trial](../../benchmarks/simd-scan/README.md#search-results-on-579)
found a substantial gain at an existing width. On 9.16 MB of streaming
input, direct 256-bit newline counts sped up the complete CLI by 1.417×
on x64 and 1.522× on ARM64. Two independent 256-bit loads per iteration
reached 1.438× and 1.550×. The private 64-byte record gave no consistent
advantage over those grouped loads. The [follow-up trial](../../benchmarks/simd-scan/README.md#counting-newlines-in-search)
checks the integrated 32-byte counter with scalar handling for short gaps
against the frozen scalar loop and grouped loads. Evaluate dense-match
latency separately from the long-gap gains.

Reconsider the word scan in log-summary only after independent full
[application trials](../../benchmarks/simd-scan/application.md) on the same
revision. Within each architecture and input, compare the 64-byte candidate
against every ordinary implementation, including the production word scan,
one 256-bit block and the grouped control. Pair times by pass before taking
the median. Use the same-binary control in both directions to gauge noise.
If the gain disappears on repetition, changes sign, or only occurs on the
synthetic long names, keep the existing dispatch. Check small inputs, p95,
CPU, peak RSS and executable bytes alongside ordinary streaming throughput.
An architecture-specific gain warrants a trial on that architecture only.
Even a repeatable application gain leaves the public mask decision separate.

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
