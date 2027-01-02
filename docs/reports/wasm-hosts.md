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

## Counting byte matches and borrowing buffer descriptors on #511

The [final instrumented run](https://github.com/CristianNichifor/crank-lang/actions/runs/52902682435)
and [paired timings](https://github.com/CristianNichifor/crank-lang/actions/runs/52902681636)
compare `9d3fb90f7` with the corrected `88fe9e995`, merged as `c0de23585`.
These results supersede the first #511 run. Both revisions' Direct module
hashes for sort and log-summary matched across profiling and both timing
hosts. The other five profiled Direct modules were unchanged.

Sort keeps both passes. `piece_count` counts line feeds to size the output
before `parse` reads digits. For a wrapping equality count over a stable
unsigned byte slice, Direct counts every match in each eight-byte group
with an exact mask, then scans the tail one byte at a time. Checked
increments stay scalar. A reader limited to length, indexing or iteration
by value can borrow a private buffer's data and length fields when other
arguments are integer literals or distinct local buffer destinations.
Other cases retain snapshots. The [transfer and count test](../../tests/test_wasm_buffer_prefix.py)
compares the combined module with scalar iteration and copied descriptors.

On large sort, `piece_count` fell from 109,123,334 to 30,661,037 executed
instructions. Total instructions fell from 699,961,813 to 621,499,455
and loads from 35,521,703 to 27,856,453. The count body grew by 85 bytes
plus one length byte, while `main` shrank by 155 bytes. The code section
payload fell from 3,027 to 2,958 bytes and the module from 3,505 to 3,436.
Log-summary shrank from 36,769 to 36,742 bytes and executed just 11 fewer
instructions on the large input.

Each cell shows the median of ten alternating candidate / base Direct
guest-time ratios and its within-host 95% bootstrap interval.

| Input | EPYC 9V74 | Neoverse-N2 |
| --- | ---: | ---: |
| sort small | 0.915 (0.819–1.019) | 1.003 (0.908–1.048) |
| sort medium | 0.871 (0.794–1.029) | 0.805 (0.777–0.841) |
| sort large | 0.831 (0.790–0.900) | 0.786 (0.772–0.796) |
| log-summary large | 0.994 (0.967–1.031) | 1.002 (0.965–1.023) |

Large sort improved in all ten pairs on each host. Small sort and large
log-summary remain inconclusive on both. In a separate paired comparison
on the corrected revision, large sort's Direct / Clang Wasm ratio was
0.979 (0.947–1.049) on x64 and 0.958 (0.952–0.973) on ARM64. Only the
ARM64 interval excluded equal time.

## Cursor replacement and checked scans on #523

The [instruction profile](https://github.com/CristianNichifor/crank-lang/actions/runs/53001181896)
tested `5c8ad1a75`. The [first two-host replay](https://github.com/CristianNichifor/crank-lang/actions/runs/53003659224)
compared merged `4b0b4bcbc` with its parent `bf77e4199`. Both compilers
used the same workload and library sources. For all three large inputs,
input hashes and each revision's Direct module hashes matched across
the profile and both replay hosts.

Each timing cell gives the median of ten paired Direct Wasm guest-time
ratios (merged / parent) and its within-host 95% bootstrap interval.
Each revision ran first five times. These were `--release` modules on
Node 24.11.1 with `--no-wasm-lazy-compilation`. Instruction counts come
from separate instrumented executions.

| Large input | Module bytes, parent → merged | Instructions removed | Xeon 8573C | Neoverse-N2 |
| --- | ---: | ---: | ---: | ---: |
| sort | 3,436 → 3,436 | 0 | 1.0108 (0.9747–1.0822) | 0.9920 (0.9862–0.9945) |
| split-once | 2,977 → 2,954 | 262,144 | 0.9666 (0.8933–1.1219) | 0.9906 (0.8817–0.9996) |
| log-summary | 36,742 → 36,733 | 7,459,732 | 1.0338 (1.0073–1.1253) | 1.0029 (0.9743–1.0212) |

Log-summary regressed in nine of ten x64 pairs. Its median ratio was
1.030 with the parent first and 1.037 with the merged revision first.
The ARM64 interval includes equal time. Split-once eliminated 65,536
loads and 65,536 stores. Its apparent 0.9% ARM64 gain is close to the
0.8% shift for byte-identical sort on that host. Neither the x64
split-once interval nor the unchanged sort control supports a general
speedup claim. These runs cover large inputs only.

The [second two-host replay](https://github.com/CristianNichifor/crank-lang/actions/runs/53004010484)
used the same revisions, flags and pairing method. Source, input and
module hashes matched the first replay. The x64 host model changed.

| Large input | Xeon 6975P-C | Neoverse-N2 |
| --- | ---: | ---: |
| sort | 0.9605 (0.9048–1.0480) | 1.0002 (0.9935–1.0098) |
| split-once | 0.9975 (0.9321–1.1116) | 1.0939 (0.9747–1.1436) |
| log-summary | 1.0198 (0.9471–1.0563) | 1.0254 (1.0117–1.0398) |

All four log-summary medians favored the parent. The repeat showed
a 2.5% slowdown on ARM64, with nine of ten pairs slower. Its x64
interval included equal time. The [#525 profile](https://github.com/CristianNichifor/crank-lang/actions/runs/53007117344)
confirmed that restoring the checked scan returned the log-summary
module to its original digest (`999133304` prefix) and preserved the
smaller split-once module (`ccb38d843` prefix).
Split-once's ARM64 median reversed direction and both repeat intervals
included equal time. Retain the smaller cursor replacement for its
reduced memory traffic without claiming a timing gain.

## Split-once byte sums on #546

The [two-host replay](https://github.com/CristianNichifor/crank-lang/actions/runs/53065006203)
compared `3e19f79c6` with its parent `15706e37a`. Both compilers used
the candidate sources. Source hashes, the 802,482-byte input and both
Direct Wasm module hashes matched across hosts. Node 24.11.1 ran with
`--no-wasm-lazy-compilation`. Each revision ran first in five of ten
pairs. The ratio is the median of candidate / parent guest times within
pairs, with a 95% bootstrap interval on that host.

| Host | Parent median ms | Candidate median ms | Paired ratio (95% interval) | Candidate faster |
| --- | ---: | ---: | ---: | ---: |
| Xeon 6975P-C | 4.39 | 4.28 | 0.950 (0.913–0.975) | 9/10 |
| Neoverse-V3 | 3.50 | 2.75 | 0.759 (0.707–0.856) | 10/10 |

Summing eight bytes at a time with a scalar tail cut executed instructions
from 19,574,731 to 15,084,011 (22.9%) and loads from 1,374,906 to 921,703
in separate instrumented runs. Sharing the checksum loop increased calls
from 65,585 to 120,197. The module grew from 2,954 to 2,999 bytes.

Keep the reduction for its lower instruction count and favorable large-input
results. Repeat the x64 timing on an independent host. Byte-identical sort
shifted 2.3% slower there and byte-identical log-summary shifted 4.9%
faster. The separate four-pair Direct / Clang comparison still favored
Clang on x64 (1.130) and Direct on ARM64 (0.854). This replay did not
measure small inputs.

## Byte search descriptors and separator constants on #558

The [large-input profile](https://github.com/CristianNichifor/crank-lang/actions/runs/53149892758)
compared `150ab2b14` with `8f6a62609` on identical inputs. The x64 host
was an AMD EPYC 7763 running Node 24.11.1 with `--no-wasm-lazy-compilation`.
The last two columns compare Direct with Clang Wasm on the candidate
using four fresh-instance pairs. Instruction counts came from separate
instrumented runs. This run did not time the parent against the candidate.

| Large input | Direct bytes, base → candidate | Direct instructions, base → candidate | Clang instructions | Direct / Clang median paired time |
| --- | ---: | ---: | ---: | ---: |
| log-summary | 36,742 → 36,734 | 1,241,240,166 → 1,237,236,820 | 910,904,466 | 1.241 |
| split-once | 2,999 → 2,957 | 15,084,011 → 15,051,227 | 18,998,276 | 1.126 |
| group-by | 10,015 → 10,015 | 878,232,687 → 878,232,687 | 874,836,798 | 1.101 |
| sort | 3,436 → 3,436 | 621,499,455 → 621,499,455 | 653,680,085 | 1.064 |

Group-by and sort retained identical Direct module hashes. Split-once
removed 32,784 instructions but still made 120,197 calls against Clang's
37. Its checksum and cursor advance accounted for 4,579,404 and 4,465,448
instructions respectively. Fewer total instructions than Clang still
left a time gap on this host.

Log-summary removed 4,003,346 instructions. The line reader still called
`index_of_from` 800,731 times, all from `next_line`. The search helper
executed 190,161,515 instructions and 1,602,193 stores. The caller immediately
matches its optional index. Test keeping that index and the checked slice
length in locals across the match. Compare both hosts and check module
size before attributing any time savings to this change.

## Immediate byte search matches on #561

The [#561 profile](https://github.com/CristianNichifor/crank-lang/actions/runs/53156428061)
compared `eadc5c595` with `8462dae07` on an AMD EPYC 7763. The inputs and
Direct base module hashes for all seven workloads matched the
[#558 candidate](https://github.com/CristianNichifor/crank-lang/actions/runs/53149892758).
Only the Direct log-summary module changed. All Clang hashes matched.

| Log-summary, large | Base | Candidate | Change |
| --- | ---: | ---: | ---: |
| Module bytes | 36,734 | 36,757 | +23 |
| Executed instructions | 1,237,236,820 | 1,213,215,621 | −24,021,199 |
| Calls | 4,802,835 | 4,002,104 | −800,731 |
| Loads | 76,643,303 | 73,441,110 | −3,202,193 |
| Stores | 32,832,917 | 28,027,800 | −4,805,117 |

Keeping the search position and length in locals removed all 800,731
calls to `index_of_from`. The reader now includes the search loop.
`parse_line_from` remained the largest function by work at 577,632,842
instructions. These counts come from separate instrumented executions.

Each run also compared its candidate against Clang on Node 24.11.1
with `--no-wasm-lazy-compilation`. The median Direct / Clang guest-time
ratio over four fresh-instance pairs moved from 1.241 to 1.118 for
log-summary and from 1.126 to 1.222 for byte-identical split-once.
The two runs do not establish a timing gain over the parent.

Split-once still spent 4,579,404 of its 15,051,227 instructions in
`checksum` across 54,612 calls. The next experiment uses a partial
first word and complete words thereafter, avoiding the scalar tail for
views of at least eight bytes. Measure short inputs and both host
architectures, including the cost of the additional setup on aligned
lengths. Keep the sort byte-count loop as a control.

## Split-once checksum tails on #563

The [#563 profile](https://github.com/CristianNichifor/crank-lang/actions/runs/53161414368)
compared `b5bf8f0a7` with `d5f8d04b9`. All seven inputs and Direct base
module hashes matched the [#561 candidate](https://github.com/CristianNichifor/crank-lang/actions/runs/53156428061).
Only the Direct split-once module changed. All Clang hashes matched.

| Split-once, large | Base | Candidate | Change |
| --- | ---: | ---: | ---: |
| Module bytes | 2,957 | 2,980 | +23 |
| Executed instructions | 15,051,227 | 14,801,187 | −250,040 |
| Loads | 921,703 | 861,462 | −60,241 |
| Instructions in `checksum` | 4,579,404 | 4,329,364 | −250,040 |
| Loads in `checksum` | 297,179 | 236,938 | −60,241 |

The word path removed 5.5% of checksum instructions and 20.3% of its
loads across 54,612 calls. On a Xeon 6975P-C running Node 24.11.1 with
`--no-wasm-lazy-compilation`, the median paired Direct / Clang guest-time
ratio was 1.034 for split-once and 1.015 for log-summary over four pairs.
The #561 host was an EPYC 7763. The profiles establish a reduction in
work, but a timing comparison needs both revisions on the same host.

Cursor advance now accounts for the most instructions (4,465,448).
The separate `split_once` helper ran 32,768 times and executed 2,935,098
instructions. Its successful path still checked the right slice against
the same length that had already established a valid separator position.
Check the emitted code after all passes and retain the trap for missing
or invalidated bounds evidence.

## Split-once suffix checks on #566

The [#566 profile](https://github.com/CristianNichifor/crank-lang/actions/runs/53168638133)
compared `5325a72ca` with `a4dc107a6`. All seven inputs and Direct base
module hashes matched the [#563 candidate](https://github.com/CristianNichifor/crank-lang/actions/runs/53161414368).
Only the Direct split-once module changed. It shrank from 2,980 to 2,971
bytes and executed 14,691,963 instructions, down from 14,801,187. Each
of 27,306 successful splits saved two local operations, one comparison
and one trap guard. Calls, loads and stores were unchanged.

The median paired Direct / Clang guest-time ratio over four pairs was
1.082 on the EPYC 9V74, versus 1.034 on the Xeon 6975P-C in #563.
The host change precludes a timing conclusion about the suffix check.

## Split-once search matches on #568

The [#568 profile](https://github.com/CristianNichifor/crank-lang/actions/runs/53178067277)
compared `56ef87c2f` with `0c312bc88`. All seven inputs and Direct base
module hashes matched the [#566 candidate](https://github.com/CristianNichifor/crank-lang/actions/runs/53168638133).
Clang modules were unchanged. Only Direct split-once changed, from 2,971
to 2,913 bytes and 14,691,963 to 14,123,983 instructions. It saved 32,768
calls, 87,380 loads and 32,768 stores. Memory fills fell from 5,463 to
one (32 bytes). The median paired Direct / Clang guest-time ratio over
four pairs was 1.051 on an EPYC 9V45. The change of host from #566
precludes a timing conclusion.

Large KV ran 1,000,003 calls to `bytes.until` for 148,292,988 instructions
including 2,000,006 trap guards. After excluding starts at or past the
end, a search from the same start can only return a position between it
and the slice length, inclusive. This makes both range guards redundant
when the descriptor and start stay unchanged.

## KV search bounds on #571

The [#571 profile](https://github.com/CristianNichifor/crank-lang/actions/runs/53188983040)
compared `15dacd475` with `b009f7538` on a Xeon Platinum 8370C. All seven
inputs matched [#568](https://github.com/CristianNichifor/crank-lang/actions/runs/53178067277).
Only the Direct KV module changed, from 60,175 to 60,157 bytes. Executed
instructions fell from 2,062,297,134 to 2,054,297,110. All 8,000,024
saved instructions came from `bytes.until`, where 1,000,003 calls now
execute zero range guards. The median paired Direct / Clang guest-time
ratio was 1.238 across four pairs. The host differed from #568, so this
ratio does not measure a speedup over the parent.

The KV checksum loop in `m26__of` accounted for 667,852,976 instructions
and 13,677,116 trap guards. Its eight-byte iteration reads two four-byte
words at offsets zero and four. A focused reproduction using `bytes.read_le`
showed three redundant checks per iteration, one for each read and one
for adding four. The loop condition proves the final byte is available.
The subtraction in the condition must still trap for a start past the end.

## KV paired word reads on #573

The [#573 profile](https://github.com/CristianNichifor/crank-lang/actions/runs/53199011494)
compared `92d502f51` with `00e95f4aa` on an EPYC 9V74. All seven inputs
matched [#571](https://github.com/CristianNichifor/crank-lang/actions/runs/53188983040).
Only Direct KV changed, from 60,157 to 60,097 bytes and 2,054,297,110
to 1,966,913,938 instructions. Paired word reads saved 87,383,172
instructions, including 8,456,436 trap guards and 5,637,624 loads. The
median paired Direct / Clang guest-time ratio was 1.286 versus 1.238
on a different host in #571. These runs cannot establish a timing gain.

KV still executed 465,581,690 more instructions than Clang. Its busiest
helper, `m26__of`, executed 580,469,804 instructions and 5,220,680 trap
guards. The emitted loop checks subtraction at entry and again before
the remaining bytes. A zero start and a single eight-byte step guarded
by eight remaining bytes prove both checks. Seven table addresses per
iteration also widen a word to add a constant before immediately
truncating to 32 bits. The low sum can be computed directly in i32.
Keep wrapping address arithmetic separate from trapping memory offsets.

## KV fixed steps and table indices on #584

The [#584 profile](https://github.com/CristianNichifor/crank-lang/actions/runs/53229056091)
compared `7f2d06f09` with `b7cccb777`. All seven inputs and Direct base
modules matched the [#573 candidate](https://github.com/CristianNichifor/crank-lang/actions/runs/53199011494).
Only Direct KV changed. The module shrank from 60,097 to 60,065 bytes.
Executed instructions fell from 1,966,913,938 to 1,906,567,850. Removing
5,220,680 guard executions saved 20,882,720 instructions, and
narrower table indices removed 39,463,368 conversions. Both runs reported
EPYC 9V74 processors. The median paired Direct / Clang guest-time ratio
was 1.119 versus 1.286 in #573. These separate runs include file access
and sync and do not isolate the effect on elapsed time.

The busiest helper, `m26__of`, still executed 520,123,716 instructions.
Four lookups in its eight-byte loop scale a shifted, masked field by
four. Folding the scale into the mask, shift and row constant removes
two instructions per lookup in the focused example. The address still
wraps in i32 before the memory instruction applies its own offset.
Confirm whole-workload counts and time in the next hosted profile.

## KV scaled fields on #589

The [#589 profile](https://github.com/CristianNichifor/crank-lang/actions/runs/53241723313)
compared `76cfff651` with `f8ed811c1`. All seven inputs and Direct base
modules matched the [#584 candidate](https://github.com/CristianNichifor/crank-lang/actions/runs/53229056091).
Only Direct KV changed. The module shrank from 60,065 to 60,053 bytes,
and executed instructions fell from 1,906,567,850 to 1,884,017,354.
Removing 11,275,248 constants and as many arithmetic operations saved
22,550,496 instructions. The median paired Direct / Clang guest-time
ratio was 1.111 on an EPYC 9V45 versus 1.119 on a 9V74 in #584.
The host change precludes a timing conclusion.

Log-summary executed 1,213,215,621 instructions against Clang's
910,904,466. Its parser `parse_line_from` executed 577,632,842
instructions over 800,000 calls. The emitted level-prefix load checked
four available bytes immediately after rejecting fewer than four.
The remaining-length test already proves the last byte exists. Keep
the subtraction trap for an invalid start and retain the load check
if the index changes or the available span is too short.

## Hash-mix variation between #584 and #589

The [#584](https://github.com/CristianNichifor/crank-lang/actions/runs/53229056091)
and [#589](https://github.com/CristianNichifor/crank-lang/actions/runs/53241723313)
profiles used Node 24.11.1 and the same two-million-round input. Each
engine produced byte-identical modules across both bases and candidates.
Direct's SHA-256 begins `8313996946ce`, Clang's `f765a059ae6a`.
The guest instruction counts were unchanged at 96,000,809 and 94,000,650.

| Run | Host | Direct median ms | Clang median ms | Median paired Direct / Clang | Four-pair range |
| --- | --- | ---: | ---: | ---: | ---: |
| #584 | EPYC 9V74 | 20.06 | 18.68 | 1.073 | 1.036–1.084 |
| #589 | EPYC 9V45 | 14.55 | 9.79 | 1.449 | 1.277–1.551 |

Both engines ran faster in #589. Clang's larger change raised the ratio.
The host and run changed together, so these results cannot attribute the
difference to a compiler change or isolate the effect of the CPU.

Direct executed 4,000,068 control instructions versus Clang's 2,000,108.
The emitted counted loop tested for exit at the top and branched back
after each increment. A focused version retaining both rotation widths
shrank from 215 to 210 function-body bytes by using the increment result
for the next test and replacing two private rotation counts with literals.
The initial test still skips empty ranges. Each round saves one branch
and one counter read. Confirm counts on the full workload and compare
both revisions on the same host before drawing a timing conclusion.

## Word reads and counted loops on #594

The [#594 profile](https://github.com/CristianNichifor/crank-lang/actions/runs/53256873512)
compared `0f43d5f3a` with `8d3d79633`. All seven inputs and Direct base
modules matched the [#589 candidate](https://github.com/CristianNichifor/crank-lang/actions/runs/53241723313).
All Clang modules remained byte-identical across the two candidates.
Instrumented runs showed the following changes to Direct.

| Large input | Module bytes, base → candidate | Instructions, base → candidate | Instructions saved |
| --- | ---: | ---: | ---: |
| log-summary | 36,757 → 36,703 | 1,213,215,621 → 1,195,247,421 | 17,968,200 |
| hash-mix | 2,424 → 2,419 | 96,000,809 → 92,000,805 | 4,000,004 |

All log-summary savings came from `parse_line_from`, including 1,796,820
fewer trap guards. In hash-mix, the loop removed 2,000,000 control
instructions and 6,000,002 local operations while adding 3,999,998
constants. Group-by, config-check and KV each shrank by 18 bytes with
unchanged executed instruction counts. Split-once and sort were byte-identical.

The table reports median paired Direct / Clang guest times over four
fresh-instance pairs per workload on Node 24.11.1. A ratio below one
favors Direct. The range shows the lowest and highest observed pairs.

| Large input | #589 EPYC 9V45 | #594 EPYC 7763 | #594 range |
| --- | ---: | ---: | ---: |
| log-summary | 1.020 | 1.106 | 1.098–1.115 |
| group-by | 1.128 | 1.100 | 0.974–1.189 |
| config-check | 1.056 | 1.088 | 0.938–1.375 |
| KV | 1.111 | 1.204 | 1.199–1.256 |
| hash-mix | 1.449 | 1.001 | 0.965–1.062 |
| split-once | 1.079 | 0.966 | 0.496–1.058 |
| sort | 0.935 | 1.104 | 1.025–1.293 |

Even unchanged sort crossed parity on different hosts. Hash-mix ran
close to Clang in #594, but these runs cannot isolate the effect of the
loop change on guest time. Replay both revisions on the same hosts with
alternating order and unchanged sort and split-once as controls.

Prioritize log-summary and KV, where all four #594 pairs favored Clang.
Trace the remaining 10,171,027 guards in `parse_line_from` and 10,009,338
in KV's `m29__add` to individual source operations. Check which bounds
survive writes before removing checks. KV timings include file access
and sync, so measure CPU work separately and verify identical final files.
