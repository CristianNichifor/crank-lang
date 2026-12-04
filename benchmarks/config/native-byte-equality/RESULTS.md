# Native byte-slice equality: paired result

The isolated native lowering is implemented at `1f80d03`. It applies only when
both equality operands are `[]u8`: equal lengths, an empty-slice short circuit,
then `memcmp`. Empty null-backed slices never reach memcmp. Existing operand
snapshots and lifetimes remain intact; no restrict/noalias annotations, wrapping
arithmetic, allocator changes or new source syntax were added. Other element
and aggregate equality continues to use its existing semantics.

The full sanitizer-enabled gate exited 0:

- 822/822 conformance cases; the unit gate passed with 303 discovered methods.
- 74 address/undefined/leak sanitizer fixtures.
- 464 Direct/Clang comparisons over all 104 supported required fixtures, zero
  unsupported/skips.
- The compiler, independent test and conformance-pin hashes matched after the
  gate. Coverage includes empty/null, overlap/same backing, all byte values,
  mismatch positions/lengths, operand effects, temporary owner lifetimes,
  mutable descriptor redirects, float signed zero/NaN and unequal record padding.

## Nine paired rounds

The baseline is `b9e3fad`; both revisions retain duplicate detection. Each round
shuffled uninstrumented and separately instrumented executables for the two
revisions and the unchanged handwritten C control. All 54 observations passed
exact output/status checks; all source, archive, generated-source, binary,
workload and tool pins matched before and after the run. Preflight passed 1,320
native oracle comparisons and four untimed Wasm control runs.

| Metric | Baseline median | Candidate median | Median paired speed ratio | C control median |
| --- | ---: | ---: | ---: | ---: |
| Native process wall | 17.731 ms | 10.247 ms | 1.744× | 9.991 ms |
| Instrumented duplicate scan | 12.149 ms | 6.700 ms | 1.802× | 6.800 ms |

The candidate was faster in 9/9 pairs for both rows. Median paired reductions
were 7.651 ms process wall and 5.571 ms duplicate-scan phase. Paired statistics
use matching rounds; they are not simply ratios/differences of the table's
medians. The [full report](results/1f80d03/report.md) preserves observed ranges
and all other phases; the [exact raw archive](results/1f80d03/raw.json) preserves
every sample and command.

The duplicate-scan baseline is the freshly measured **12.149 ms**, not the earlier
13.456 ms profile. The native candidate is close to the same-session C control
on this workload; that is not a general language-performance parity claim.
Process wall includes startup, input/output and cleanup. Phase values come from
separate clock-instrumented builds, omit some work, and can affect optimization.
For example, the instrumented UTF-8 phase was higher in 9/9 pairs, with its
median increasing from 0.147 to 0.198 ms; its cause is unestablished. Not every
measured phase improved. Field timing has the previously documented
three-call versus one-block clock asymmetry against the C reference.

The project was quiet during timing, but there was no machine-wide isolation.
Caches were warm/unmanaged. Nine rounds and their observed ranges are local
empirical evidence, not confidence intervals or guarantees for other workloads.
An initial launch stopped at the premeasurement pin check because `python3`
was a different path alias from the verified `python`; both resolved to the same
binary/hash. No samples were collected by that attempt. The completed run used
the exact verified executable path, without changing verification data.

## Wasm remains separate

Direct Wasm artifacts were byte-identical across the two revisions. Clang Wasm
standard sections were identical; custom debug paths can differ. The Wasm
allocator and equality loop were not changed or timed in this experiment.
The header-scan versus free-list allocator question remains a separate
investigation. This change improves the constant cost of byte comparison; it
does not remove the configuration parser's quadratic duplicate lookup.
