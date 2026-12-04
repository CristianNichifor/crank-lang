# Native configuration diagnostic profile

This experiment changes diagnostic copies only. Disabling duplicate detection is not a valid parser optimization: duplicate inputs intentionally change behavior. No compiler, library or benchmark port was changed.

Measured source revision: `6751c34c2c04f98f5c9285f3b4b294d4b2e195e6`. 9 randomized paired rounds on the same unique 2,048-entry input.

| Backend | Baseline process ms | Duplicate-disabled process ms | Paired removal difference ms |
| --- | ---: | ---: | ---: |
| unified | 18.429 [17.923–19.127] | 3.085 [2.725–3.321] | 15.347 [14.727–15.968] |
| c | 10.435 [9.910–12.161] | 2.740 [2.551–2.992] | 7.704 [7.359–9.288] |

The removal difference includes resulting compiler/code-layout changes and scheduling noise; it is not an exact attribution of the previous benchmark gap. These are native process-wall times, including startup and IO.

| Instrumented backend | Input ms | UTF-8 ms | Duplicate scan ms | Field construction ms | Table growth ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| unified | 0.241 [0.217–0.332] | 0.164 [0.146–0.186] | 13.456 [11.524–14.529] | 0.579 [0.555–0.680] | 0.030 [0.027–0.039] |
| c | 0.245 [0.212–0.305] | 0.116 [0.098–0.129] | 7.524 [6.632–8.955] | 0.334 [0.273–0.390] | 0.035 [0.032–0.048] |

Phase builds have coarse clock instrumentation, not per-iteration counters. Scopes are inclusive of callees; see each generator’s notes for exact boundaries. They do not cover every parse/summary/cleanup operation. Instrumentation can alter optimization; do not subtract these numbers from uninstrumented process times.

## Counter-only observations

Counters are from separately compiled instrumented copies, not the timed baseline or phase binaries. Requested memcpy sizes do not prove physical memory traffic. Realloc-internal copies and compiler-generated moves are not counted.

### unified, large input

| Counter | Count / requested bytes |
| --- | ---: |
| allocation_requests | 6163 |
| malloc_calls | 6163 |
| allocation_successes | 6163 |
| allocation_requested_bytes | 908471 |
| allocation_successful_bytes | 908471 |
| frees | 6163 |
| input_growth_copied_bytes | 258048 |
| memcpy_requested_bytes | 249335 |
| prior_entry_visits | 2096128 |
| key_comparisons | 31744 |

### c, large input

| Counter | Count / requested bytes |
| --- | ---: |
| allocation_requests | 6156 |
| allocation_successes | 6156 |
| allocation_requested_bytes | 388279 |
| allocation_successful_bytes | 388279 |
| frees | 6157 |
| reallocation_requests | 7 |
| reallocation_successes | 7 |
| reallocation_requested_bytes | 520192 |
| reallocation_successful_bytes | 520192 |
| input_growth_copied_bytes | 0 |
| memcpy_requested_bytes | 138896 |
| entry_growth_copied_bytes | 98256 |
| decoded_value_bytes | 151079 |
| prior_entry_visits | 2096128 |
| key_comparisons | 31744 |

## Limits

- No perf sample was collected: perf is not installed. No packages or kernel settings were changed.
- Project-only quiet window, warm unmanaged caches, no machine-wide isolation. Ranges are observed min–max, not confidence intervals.
- The same generated input/oracle is used throughout; full-semantic variants also pass the original parser corpus. The skipped variant is checked only on known-unique inputs plus an explicit altered-semantics witness.
- Neither similar Zig/Unified timings nor this experiment proves bounds-check overhead. Native generated equality is a scalar byte loop without per-byte bounds traps; the reference uses memcmp.
- This native experiment does not establish why direct Wasm beat Clang Wasm. Both Wasm backends use custom first-fit allocation; Clang Wasm does not call libc malloc/realloc here.

Generator notes:

- unified: Baseline is ordinary CBackend output compiled with the native release flags.
- unified: no_duplicates omits only the prior-entry loop. It is for known-unique input and accepts duplicate keys.
- unified: Allocation requests count all calls entering uni_allocate, including zero and over-limit requests. malloc_calls counts only calls passing that guard and excludes other libc internal allocations. Both counters exclude source-level size rejections before uni_allocate. Frees count non-null uni_release calls.
- unified: Copy counts are input growth loop bytes and explicit generated memcpy request bytes. They exclude compiler-generated copies and implementation details of libc.
- unified: Phase clocks are monotonic, non-nested elapsed intervals inclusive of callees and the failure cleanup contained in the duplicates and growth regions. Input includes buffering; growth measures the full-list branch before entry push. The phases build has no counters.
- unified: Unified measures each of the three field calls separately. The C reference measures one field block, so clock overhead differs and the field times are not exactly comparable.
- unified: Diagnostic builds can change optimizer output. Unmeasured parser work and clock overhead prevent interpreting the phase sum as an uninstrumented end-to-end timing.
- c: No-duplicates skips the duplicate scan for known-unique workload diagnostics. It accepts duplicate keys.
- c: Allocation counters cover explicit malloc, including entry storage and fields. Reallocation counters cover stdin buffer requests (including its initial allocation) and record requested capacities.
- c: Frees counts explicit free calls with non-null pointers. Realloc may internally resize, move or release allocation storage. Those libc operations are unobserved, and there is no explicit C input-growth copy to count.
- c: Memcpy bytes count requested source-level copies of fields and entry storage. Decoded value bytes count writes in the value-decoding loop separately.
- c: Monotonic phase intervals are disjoint and include callees. Input includes reading and realloc. Growth is entry storage only. Line scanning, bookkeeping, summary and cleanup are outside these scopes.
