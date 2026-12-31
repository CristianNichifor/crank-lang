# Direct and Clang Wasm on two hosts

In the [30 December 2026 run](https://github.com/CristianNichifor/crank-lang/actions/runs/52766085529)
at `a32a05e83`, Direct took longer in all 24 pairs for sort, split-once
and log-summary. The largest median gap was 42.3% on ARM64 log-summary.
Group-by also favored Clang in all eight pairs. Direct produced smaller
modules for all four workloads.

## Large inputs

The [x64 job](https://github.com/CristianNichifor/crank-lang/actions/runs/52766085529/job/163318725334)
used an AMD EPYC 9V74. The [ARM64 job](https://github.com/CristianNichifor/crank-lang/actions/runs/52766085529/job/163318725873)
used a Neoverse-N2. Both used Clang 22.1.8 and Node 24.11.1 with
`--no-wasm-lazy-compilation`. Each engine's module hash, input and expected
results matched across hosts.

Each row gives median guest times in milliseconds for four fresh instances
per engine. The ratio is the median of the four paired Direct / Clang times.
The last two columns split the pairs by which engine ran first. Each covers
two pairs. See the [offline comparison guide](../guides/wasm-host-comparison.md)
for the first three workloads. The group-by rows use the same calculation
on the `guest_ratios` array in each artifact's `profiles.json`.

| Workload | Host | Direct ms | Clang ms | Ratio | Direct first | Clang first |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| sort | x64 | 78.10 | 60.29 | 1.294 | 1.330 | 1.218 |
| sort | ARM64 | 74.36 | 59.94 | 1.237 | 1.247 | 1.232 |
| split-once | x64 | 5.17 | 4.18 | 1.222 | 1.204 | 1.240 |
| split-once | ARM64 | 4.06 | 3.66 | 1.161 | 1.099 | 1.165 |
| log-summary | x64 | 87.10 | 72.48 | 1.196 | 1.299 | 1.173 |
| log-summary | ARM64 | 91.81 | 64.15 | 1.423 | 1.443 | 1.419 |
| group-by | x64 | 112.90 | 92.79 | 1.277 | 1.148 | 1.345 |
| group-by | ARM64 | 123.98 | 90.94 | 1.364 | 1.367 | 1.364 |

## Where to look next

Separate instrumented executions of the same modules gave identical guest
instruction counts on both hosts. These counts locate work. They cannot
explain the cost of each instruction after Node compiles it.

| Workload | Direct bytes | Clang bytes | Direct instructions | Clang instructions |
| --- | ---: | ---: | ---: | ---: |
| sort | 3,502 | 14,037 | 711,482,363 | 653,680,085 |
| split-once | 3,040 | 9,070 | 20,677,061 | 18,998,276 |
| log-summary | 37,061 | 105,987 | 1,269,615,520 | 910,904,466 |
| group-by | 10,142 | 27,410 | 943,332,799 | 874,836,798 |

- **Log-summary.** Inspect how `add_line` handles parser results. It accounted
  for 25,547,840 of Direct's 25,624,868 bytes copied by `memory.copy`.
  Clang copied 21,541 bytes across the whole run. Test whether a result can
  stay in place without changing aliasing or error behavior.
- **Sort.** Direct executed 92 fewer loads and 1,065 fewer stores than Clang
  across the whole run, alongside 34,856,667 more local operations and
  27,036,167 more control instructions. Inspect the loops in `parse` and
  `piece_count` before targeting load elimination.
- **Split-once.** The iterator advance and `split_once` each ran 32,768 times
  with zero frame setup instructions. Examine result stores and call
  boundaries. Direct executed 365,989 stores across the run and Clang 108.
- **Group-by.** Direct entered `hash_bytes_unstable` a million times and
  `bytes_equal` 981,621 times. Measure the effect of specializing these hot
  calls before expanding the general inlining budget.

This run compares two backends at one revision. It cannot establish a change
against an earlier compiler. For each experiment, time the original and
modified Direct modules in both orders on each host, retain the output
checks, and check small inputs and module size before adopting the change.

## Changes measured on #493

The [x64 comparison](https://github.com/CristianNichifor/crank-lang/actions/runs/52766954485)
ran the same inputs through the merged test tree `eb2b82a3e` and its
base `a32a05e83`. The table compares instrumented Direct modules.

| Large input | Base instructions | Candidate instructions | Change |
| --- | ---: | ---: | ---: |
| sort | 711,482,363 | 699,961,813 | −11,520,550 |
| split-once | 20,677,061 | 20,431,307 | −245,754 |
| KV | 2,075,601,857 | 2,073,601,851 | −2,000,006 |

Moving fixed scan distances outside the loop trades some entry and exit
work for fewer instructions per iteration. Sort grew from 3,502 to 3,505
bytes. Verify short scans separately. Split-once executed 109,224 fewer
loads while stores held at 365,989. Its module shrank by 23 bytes.
Log-summary and group-by instruction totals were unchanged. The timing
pairs in this run compare Direct with Clang at the candidate revision.
They do not measure elapsed time saved over the base.

## Paired compiler timings on #494

The [two-host run](https://github.com/CristianNichifor/crank-lang/actions/runs/52775232684)
compared Direct Wasm from `b41ec21b4` with its parent `735d339b6`.
Both compiled the same candidate sources. Each cell gives the median
candidate / parent guest time ratio over ten alternating pairs, followed
by the within-host 95% bootstrap interval.

| Large input | Xeon 6975P-C | Neoverse-V3 | Instructions removed |
| --- | ---: | ---: | ---: |
| log-summary | 0.974 (0.918–1.123) | 0.972 (0.968–0.984) | 4,790,172 |
| group-by | 0.944 (0.868–1.005) | 0.986 (0.976–0.998) | 10,000,000 |

Both changed modules won nine of ten ARM64 pairs. Neither x64 interval
excluded equal time. The [instrumented comparison](https://github.com/CristianNichifor/crank-lang/actions/runs/52771642306)
found 77,412 bytes copied in log-summary, down from 25,624,868. Group-by
made 981,621 fewer calls. The change in work is larger than the elapsed
time savings. Recheck on another host before generalizing the ratios.

## Subslice results and parser fields on #502

The [instrumented run](https://github.com/CristianNichifor/crank-lang/actions/runs/52878862235)
compared `e69a3424d` with `2e22f348e` on identical large inputs. Both
revisions' Direct module hashes matched the [paired timing run](https://github.com/CristianNichifor/crank-lang/actions/runs/52878862189)
on both hosts. Ratios are median candidate / base Direct guest times
over ten alternating pairs with within-host 95% bootstrap intervals.

| Large input | Instructions removed | Module bytes, base → candidate | Xeon 6975P-C | Neoverse-N2 |
| --- | ---: | ---: | ---: | ---: |
| split-once | 594,432 | 3,017 → 2,977 | 0.970 (0.886–1.122) | 1.020 (0.979–1.106) |
| log-summary | 23,585,171 | 37,034 → 36,769 | 1.001 (0.921–1.050) | 0.955 (0.938–0.969) |
| sort | 0 | 3,505 → 3,505 | 1.025 (0.922–1.072) | 1.003 (0.993–1.013) |

Split-once executed 27,306 fewer stores, one per successful split. Log-summary
executed 3,994,248 fewer loads and 3,196,716 fewer stores. Only ARM64
log-summary improved in all ten pairs with an interval excluding equal
time. Sort's module was byte-identical across revisions.

In sort, `piece_count` accounted for 109,123,334 of 699,961,813 executed
instructions. It counts line feeds to size the output before `parse`
reads the digits. Keep both passes for parity with the C workload. The
next experiment counts eight bytes at a time for a wrapping equality
count over a stable byte slice. The mask must count every matching byte
exactly once, including adjacent matches. A search that stops at the
first hit can tolerate extra later bits. A count cannot. Check short
inputs, module size and paired times separately before drawing a
performance conclusion.

The word loop adds code before the existing scalar tail. To reduce
descriptor traffic at the same time, a direct slice reader can borrow
the matching data and length fields of a private buffer. The reader
must use only indexing, length reads or iteration by value, with no
calls except wrapping arithmetic and constant error exits. Other
arguments must be integer literals or distinct local buffer destinations.
The [transfer and count test](../../tests/test_wasm_buffer_prefix.py)
compares the combined module with scalar iteration and copied descriptors.
The application's own static and dynamic budgets still apply.
