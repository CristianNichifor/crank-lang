# Findings: duplicate comparison dominates this native workload

[The nine-round diagnostic profile](results/6751c34/report.md) narrows the next
experiment. All 54 measured executions matched their declared outcomes, after
1,328 preflight comparisons and six checked counter captures. The compiler,
parser and language ports were unchanged. The [raw archive](results/6751c34/raw.json)
is an exact copy of the measured output, including source/generated-code/binary
hashes and all samples.

## Removal experiment

| Backend | Original process median | Duplicate-disabled median |
| --- | ---: | ---: |
| Unified native | 18.429 ms | 3.085 ms |
| C | 10.435 ms | 2.740 ms |

Across matched round IDs, the median Unified-minus-C difference was 7.994 ms
with the original code and 0.323 ms with duplicate search removed. This strongly
localizes the discrepancy to the duplicate-search path on this input. It is not
an exact attribution of the older 7.823 ms benchmark gap: scheduling and compiler
output change, and the scan-disabled variant deliberately accepts duplicates.
It is not a proposed parser implementation.

Separate instrumented phase medians were:

| Phase | Unified | C |
| --- | ---: | ---: |
| Input read/growth | 0.241 ms | 0.245 ms |
| UTF-8 validation | 0.164 ms | 0.116 ms |
| Duplicate scan | 13.456 ms | 7.524 ms |
| Owned field construction | 0.579 ms | 0.334 ms |
| Entry table growth | 0.030 ms | 0.035 ms |

These are instrumented scopes, not additive fractions of uninstrumented process
wall time. Field clocks have a specific asymmetry: three calls per entry are
timed in Unified versus one combined block in C. Their clock/optimizer overhead
is different. Input and UTF-8 are already sub-millisecond here, not an observed
1–2 ms bottleneck. Allocation churn is not a measured 3–4 ms explanation.

## What the counters establish

The 2,048 unique entries visit `2048 * 2047 / 2 = 2,096,128` prior entries.
Only 31,744 comparisons reach the key, because section comparison short-circuits.
This is not 2.1 million full `(section,key)` comparisons.

Both programs allocate three independently owned fields per entry: section,
key and decoded value. The C reference does not reuse scratch storage in place
of owned results. The parser already computes decoded length before constructing
ByteBuilder, reserves that length exactly, and finishes without copying or allocating
a second result buffer.

- Unified: 6,163 actual malloc calls and 6,163 non-null frees.
- C: 6,156 explicit malloc calls, seven input realloc calls and 6,157 explicit
  non-null frees. Realloc's internal release/move operations are not visible.
- Unified requested 908,471 bytes across allocations; C requested 388,279 via
  malloc plus 520,192 via realloc: the same total requested capacities. These
  sums are not peak live memory or total physical copying.

Unified explicitly copied 258,048 input-growth bytes. C uses realloc, whose
internal copying is unknown. Its zero explicit-copy counter does not imply zero
physical copying. Likewise, memcpy counters differ because C decodes values
through stores while Unified also uses bulk copy for decoded runs; do not treat
those counters as a normalized total traffic comparison.

## Correct target, bounded claims

Generated native equality checks the two slice lengths and loops over their
bytes. There is no per-byte bounds trap in that loop. The C reference uses
`memcmp`. A small, semantics-preserving lowering of equality for eligible
contiguous u8 slices to length check plus zero-length guard plus memcmp is the
next isolated optimization worth testing. It needs no blanket restrict
annotation, no new user syntax and no change to checked arithmetic.

Blanket restrict/noalias is unsound for currently permitted mutable-slice
redirects; read-only views can also overlap. A memcmp call is not a guarantee of
one SIMD instruction. Performance and libc/target lowering must be measured.
Do not apply bytewise equality to general padded records, floats or other
representations with different semantic equality.

Hashed lookup would remove the parser's quadratic scaling and remains a useful
collection foundation, but these results do not require a general Hashable
interface before testing the existing byte-equality lowering. No quantitative
speedup target or C-parity promise is established for this or other workloads.
Wrapping arithmetic is not an implemented license to remove the parser's
checked overflow behavior.

Finally, this native experiment does not explain the earlier Wasm ordering.
Clang Wasm uses Unified's custom first-fit allocator, not libc malloc/realloc.
Its allocator scans all allocation headers; the direct allocator traverses a
free list. The timing impact of those different paths needs a separate Wasm
experiment. Neither backend's reported timing establishes an OSR explanation.
