# Python compiler performance and cleanup

This plan uses the tested [#477 revision](https://github.com/CristianNichifor/crank-lang/pull/477)
`40ff3d433`, merged as `ba2a92909`. The original measurements precede the
expanded C input support. Repeat them on the new base before crediting a
change. The proposed targets below are review criteria. Existing CI limits
still apply.

## Editor opening after #602

The [x64 opening replay](https://github.com/CristianNichifor/crank-lang/actions/runs/53299905918)
compared #601 and #602 in six rounds with an identical candidate control.
Each cell gives a median in milliseconds for ordinary opening, including
diagnostics for both documents.

| Project | #601 | #602 | Repeated #602 |
| --- | ---: | ---: | ---: |
| Formatter | 1,777 | 1,745 | 1,791 |
| Build tool | 1,393 | 1,351 | 1,366 |
| KV | 795 | 801 | 780 |

None of the 36 ordinary and preview openings reached 500 ms. The two
candidate medians for Formatter and KV lie on opposite sides of the base.
Compare revisions within a trial because hosts differ between trials.

The separate instrumented candidate attributed 115, 104 and 43 ms to
specialization in project order. Formatter also spent 95 ms on brands.
Measure each pass independently and compare whole opening times without
tracing before drawing conclusions.

The [experimental restart trial](https://github.com/CristianNichifor/crank-lang/actions/runs/53299905951)
rechecked only the provider in all four selective build tool runs on
each host. Median opening after a private change fell from 370 to 192 ms
on x64 and from 293 to 157 ms on ARM64 compared with rechecking both
modules. Formatter and KV kept both checks. The experiment requires a
saved project and does not apply to a first opening.

## Editor opening after #600

The [x64 comparison](https://github.com/CristianNichifor/crank-lang/actions/runs/53290579121)
paired #599 with the first #600 candidate (`ab8e3234c`) on a Xeon 6975P-C.
Each ordinary opening includes diagnostics for both documents. Times in
milliseconds are medians of six rounds. The control repeats the candidate
to estimate timing variation on the same host.

| Project | #599 | Candidate | Reduction still needed for 500 ms |
| --- | ---: | ---: | ---: |
| Formatter | 1,286.52 | 1,277.77 | 61% |
| Build tool | 1,064.95 | 1,061.24 | 53% |
| KV | 632.38 | 630.18 | 21% |

Across ordinary and preview modes the candidate opened faster in 29 of
36 pairs. Only the ordinary formatter improvement exceeded the control
range. All 36 sessions matched fresh answers and missed the opening target.

Separate instrumented runs attributed 331, 285 and 182 ms to source
bodies in the same project order. Lowering still had 342, 265 and 152 ms
outside the individually timed calls. Split that remaining interval before
choosing the next pass to optimize. Tracing adds overhead, so judge changes
using the paired openings above.

The [restart experiment](https://github.com/CristianNichifor/crank-lang/actions/runs/53290579259)
reused unchanged results in 72 cases. All 18 changed-provider trials
rechecked two modules. In the build tool on x64, checking the importer
`main.crk` took 263 ms against 83 ms for the provider `messages.crk`.
Check importer freshness after private edits, interface changes and undo.

## Editor opening after #574

The [x64 replay](https://github.com/CristianNichifor/crank-lang/actions/runs/53202888414)
used Python 3.14.0 on an AMD EPYC 9V45. Six balanced rounds per project
compared base `cc34ee4d1`, candidate `587760c45` and an identical candidate
control. Only the candidate and control supported the requested syntax
preview. Full opening includes entry and import diagnostics in every arm.
All times are milliseconds. With six observations, nearest-rank p95 is
the maximum. Ratios pair openings within each round before aggregation.

| Project | Entry preview median / p95 | Full open median, base → candidate | Candidate full p95 | Control median | Candidate/base | Control/candidate range |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Formatter | 2.12 / 2.24 | 1466.98 → 1469.95 | 1560.96 | 1462.54 | 1.016 | 0.955–1.004 |
| Build tool | 5.72 / 6.11 | 1046.05 → 1112.80 | 1120.80 | 1103.33 | 1.058 | 0.964–1.046 |
| KV | 4.31 / 4.45 | 588.76 → 599.48 | 623.49 | 601.40 | 1.021 | 0.975–1.025 |

The build tool took 66.75 ms longer to open by difference of medians
(6.4%). Five of six pairs were slower. Entry diagnostics account for most
of that difference (1017.55 → 1081.02 ms). The separate opener trace
checked 46 modules for this entry. The paired run cannot isolate the
cost of the preview, disk probes or individual build-tool modules. The
formatter's paired ratio also exceeded its control range. KV remained
inside its range. None of the 54 sessions met the 500 ms full-open target.

| Project | First navigation median / p95 | Undo median / p95 | Warm reopen median, base → candidate | Candidate reopen p95 | Reopen with navigation median, base → candidate |
| --- | ---: | ---: | ---: | ---: | ---: |
| Formatter | 42.64 / 45.33 | 17.97 / 19.01 | 249.08 → 201.24 | 223.42 | 260.75 → 214.53 |
| Build tool | 58.45 / 63.30 | 48.82 / 50.52 | 145.52 → 29.38 | 30.35 | 257.49 → 148.52 |
| KV | 36.78 / 38.50 | 22.63 / 24.20 | 83.92 → 48.09 | 67.15 | 86.36 → 57.08 |

All sessions matched fresh answers and met the 200 ms first-navigation
and 75 ms undo targets. Warm reopen closes and reopens the import while
the entry stays active. The last column sums reopening and both lookups
in each session before taking the median. KV navigation after reopening
rose from 2.49 to 8.99 ms even as the combined interval fell. The
formatter's median first response on reopening was 186.25 ms. Inspect
collection after the preceding navigation reply in the next trace.

In the two instrumented formatter traces, `syntax/constants.crk`,
`syntax/messages.crk`, `syntax/parser.crk` and `syntax/declarations.crk`
together used about 539 ms of entry checking and lowering including module
loading. In the definition-first trace these modules spent 98.6 ms in
source function blocks, 52.6 ms in arena provenance, 43.0 ms in origins
and 36.2 ms in specialization.

The follow-up gives the first entry's preview tree to its module store
once, uses the compiler's input digests at publication, and avoids
rebuilding call argument lists during module resolution. Module lowering
reuses registered concrete calls, and origin analysis shares the projection
of an argument between its loan and return value. The recursive view
fixture reduced call-site specialization requests from 11 to one generic
request with identical dumped IR. These work counts need a hosted replay
to establish elapsed impact. The [paired protocol](build-watch.md)
now compares both client modes and traces all three projects separately.
Restarting a server remains a separate [trial](../internals/editor-restart.md).

## Editor opening after #568

The [x64 replay](https://github.com/CristianNichifor/crank-lang/actions/runs/53178067202)
used Python 3.14.0 on an AMD EPYC 9V45. Each project ran six balanced
orders of base `56ef87c2f`, candidate `0c312bc88` and an identical candidate
control. Opening includes entry and import diagnostics after initialization.
Times are medians in ms. Ratios pair openings within each round before
taking the median or range.

| Project | Base → candidate opening | Control opening | Candidate/base | Control/candidate range | Candidate first navigation | Candidate undo |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Formatter | 1324.8 → 1301.2 | 1306.5 | 0.985 | 0.986–1.061 | 38.0 | 15.3 |
| Build tool | 1074.3 → 1045.3 | 1062.8 | 0.975 | 0.991–1.044 | 55.9 | 44.4 |
| KV | 593.8 → 605.2 | 601.6 | 1.012 | 0.964–1.050 | 36.6 | 22.9 |

All 54 sessions matched fresh answers and met the 200 ms navigation and
75 ms undo targets. None opened within 500 ms. Formatter and build tool
opening ratios fell below their respective control ranges. KV remained
within its control range. The CPU differs from #567.

In two separate formatter entry traces, native evidence took less than
0.08 ms. Arena provenance took 114.6–122.9 ms across 631 function runs
and 890 passes. The follow-up shares initial parameter values within
one analysis by parameter position, type and borrowing mode. A binding
update replaces its value. This reduced `Value` constructions from 167
to 62 in the imported allocator editor fixture. The effect on elapsed
opening time still needs a paired replay.

## Editor opening after #567

The [x64 replay](https://github.com/CristianNichifor/crank-lang/actions/runs/53174633292)
used Python 3.14.0 on an AMD EPYC 9V74. Each project ran six balanced
orders of base `1b7353413`, candidate `4ae907f0b` and an identical candidate
control. Opening includes entry and import diagnostics after initialization.
Times are medians in ms. Ratios pair openings within each round before
taking the median or range.

| Project | Base → candidate opening | Control opening | Candidate/base | Control/candidate range | Candidate first navigation | Candidate undo |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Formatter | 2110.0 → 2100.0 | 2109.1 | 0.994 | 1.002–1.010 | 63.6 | 25.6 |
| Build tool | 1684.5 → 1673.3 | 1677.9 | 0.992 | 0.985–1.020 | 88.4 | 71.7 |
| KV | 971.5 → 971.9 | 970.8 | 1.000 | 0.988–1.008 | 58.8 | 37.0 |

All 54 sessions matched fresh answers and met the 200 ms navigation and
75 ms undo targets. None opened within 500 ms. The formatter's small
improvement fell below its control range. Build tool and KV fell inside
theirs. The paired KV slowdown from #565 did not recur. Different processors
limit comparisons of absolute times between these runs.

Two separate formatter entry traces spent 957–962 ms checking and
889–890 ms lowering. Arena provenance took 170–171 ms and origins
140–142 ms. Both can reject a program before any navigation request.
Keep them on the diagnostics path. Native evidence took 16.7–17.1 ms.
Formatter modules spell `extern`, `unsafe` and `NativeAllocator` inside
strings. The follow-up filters those candidates using lexer spellings
before importers inherit them. This removes both native evidence walks
in the focused two-file editor fixture. Measure elapsed impact in a
subsequent paired replay.

## Editor opening after #565

The [x64 replay](https://github.com/CristianNichifor/crank-lang/actions/runs/53165887064)
used Python 3.14.0 on an AMD EPYC 9V45. Each project ran six balanced
orders of base `c7638d653`, candidate `0d7bd8288` and the same candidate
as control. Opening covers entry and import diagnostics after initialization.
Times are medians in ms. Ratios pair openings within each round before
taking the median or range.

| Project | Base → candidate opening | Control opening | Candidate/base | Control/candidate range | Candidate first navigation | Candidate undo |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Formatter | 1382.0 → 1387.0 | 1386.4 | 1.001 | 0.990–1.020 | 39.6 | 15.7 |
| Build tool | 1087.0 → 1081.4 | 1082.8 | 0.996 | 0.959–1.037 | 56.9 | 46.0 |
| KV | 615.1 → 628.5 | 613.9 | 1.029 | 0.922–1.015 | 37.3 | 23.3 |

All 54 sessions matched fresh answers and met the 200 ms navigation and
75 ms undo targets. None opened within 500 ms. Formatter and build tool
opening ratios fell inside their control ranges. KV opened more slowly
in five of six pairs and its ratio exceeded the control range. The
identical control's opening median was 1.2 ms below base. Repeat the
paired KV run before attributing the difference to the compiler changes.

The two separate formatter entry traces spent 628–642 ms checking and
574–583 ms lowering 46 modules. Arena provenance took 118.9–119.7 ms
on the candidate and 120.1–124.6 ms on base. These traces cannot isolate
the effect of the projection change or establish an opening speedup.

Next, split the remaining 309–316 ms in the checker’s `checking` category
after function blocks, generic data, early headers and trait indexing
are accounted for. Just four modules contributed 139–142 ms, about 45%
of that remainder, in both traces. Start with `core/fs.crk`,
`core/host.crk`, `syntax/constants.crk` and `syntax/messages.crk`. Measure
declaration validation and signature checks separately before deciding
what can safely be reused across importers.

## Editor opening after #562

The [x64 replay](https://github.com/CristianNichifor/crank-lang/actions/runs/53158584824)
used Python 3.14.0 on an AMD EPYC 9V45. Each project ran six balanced
orders of base `e25aa14e6`, candidate `3c5436724` and a repeat of the
candidate as control. Opening starts after initialization and runs through diagnostics
for both documents, excluding server startup. Times are medians in ms.
Ratios pair openings within each round before taking the median or range.

| Project | Base → candidate opening | Candidate/base | Control/candidate range | Candidate first navigation | Candidate undo |
| --- | ---: | ---: | ---: | ---: | ---: |
| Formatter | 1352.3 → 1340.0 | 0.989 | 0.979–1.062 | 38.8 | 15.3 |
| Build tool | 1064.5 → 1056.7 | 0.988 | 0.958–1.057 | 55.9 | 44.7 |
| KV | 617.1 → 602.9 | 0.985 | 0.968–1.014 | 36.9 | 22.8 |

All 54 sessions matched fresh answers and met the 200 ms navigation and
75 ms undo targets. None met 500 ms opening. Each opening ratio fell
inside its control range. The processor changed since #559, so compare
each candidate with its own base. The formatter median still exceeds
the opening target by 840 ms.

In two separately instrumented formatter replays, checking took
624–626 ms and lowering took 567–572 ms across 46 modules. Function
blocks accounted for 258–260 ms of checking. The largest named lowering
costs were arena provenance at 117–119 ms and origins at 96–97 ms.
Arena provenance overlapped the base range of 115–123 ms, so the
scope-index change has no clear timing result yet.

The next change avoids querying ownership types when a field or index
has no owner paths to project. It also retains slice element paths in
one pass while preserving the address dependencies. In the focused
editor fixture with an imported allocator, ownership-type queries at
these projections fell from 88 to 1 and path projections from 36 to 7.
These counts measure compiler work. Check latency in a new paired run.
Reaching 500 ms also requires reductions in checking and other lowering
passes.

## Editor opening after #559

The [x64 run](https://github.com/CristianNichifor/crank-lang/actions/runs/53151766171)
used Python 3.14.0 on an AMD EPYC 9V74. Each project ran six balanced
orders of base `31213cfe0`, candidate `9b0baa07b` and a repeat of the
candidate as control. Opening covers entry and import diagnostics after
initialization. Times are medians in ms. Ratios pair openings within
each round before taking the median or range.

| Project | Base → candidate opening | Candidate/base | Control/candidate range | Candidate first navigation | Candidate undo |
| --- | ---: | ---: | ---: | ---: | ---: |
| Formatter | 1695.3 → 1664.5 | 0.982 | 0.981–1.010 | 50.0 | 20.1 |
| Build tool | 1352.9 → 1328.5 | 0.977 | 0.986–1.007 | 71.4 | 57.4 |
| KV | 790.9 → 777.2 | 0.984 | 0.971–1.013 | 47.7 | 29.8 |

All 54 sessions matched fresh answers and met the 200 ms navigation and
75 ms undo targets. None met 500 ms opening. Only the build tool’s paired
ratio fell below its observed control range. The formatter still needs
about 1.16 seconds removed from its opening median to reach 500 ms.

Two separate instrumented formatter replays expose where the first entry
opening spent time. The ranges cover the two navigation orders. Instrumented
runs are excluded from the medians above.

| Entry opening stage | Exclusive stage total (ms) | Components within that total (ms) |
| --- | ---: | --- |
| Discovery | 167.9–170.3 | Lexing 49.5–50.1, parsing 77.4–78.8, source reads 3.2–3.3 |
| Module loading | 156.5–159.9 | Module resolution about 125 in the definition-first trace |
| Checking | 755.6–779.9 | Function blocks 324.1 in the definition-first trace |
| Lowering | 700.9–720.4 | Arena provenance 135.9–140.4, origins 108.4–111.3 |
| Editor capture around the check | 11.6–11.7 | Includes header projection and detachment |

Prioritize checking and lowering across the 46 modules. Even eliminating
all discovery and capture work would leave both major stages individually
above 500 ms. Each trace recorded 631 function runs and 890 passes in
arena analysis, including allocator-free summaries. The next change defers
scope indexing in temporary editor IR until a store or fixed-region
declaration needs it. Compare the next paired run with its own base and
control before assigning any latency gain to this change.

## Editor opening after #517, #519 and #522

Each project ran six balanced orders of base, candidate and a second
candidate control. Each session launches a fresh server. Opening starts
after initialization and ends at the imported file's diagnostics, excluding
process launch. The table shows base → candidate opening medians in ms.
The last column pairs formatter sessions before taking the median ratio,
then gives the observed control/candidate range.

| Run and CPU | Formatter | Build tool | KV | Formatter ratio and control range |
| --- | ---: | ---: | ---: | ---: |
| [#517](https://github.com/CristianNichifor/crank-lang/actions/runs/52986083309) EPYC 9V74 | 1881.6 → 1873.7 | 1392.9 → 1400.2 | 794.7 → 792.9 | 1.007 (0.973–1.002) |
| [#519 PR](https://github.com/CristianNichifor/crank-lang/actions/runs/52990620590) EPYC 9V74 | 1847.1 → 1821.3 | 1391.3 → 1378.4 | 793.7 → 792.5 | 0.985 (0.996–1.020) |
| [#519](https://github.com/CristianNichifor/crank-lang/actions/runs/52992897319) EPYC 9V45 | 1582.7 → 1538.8 | 1164.6 → 1156.8 | 632.0 → 632.8 | 0.975 (0.955–1.023) |
| #519 Neoverse-V3 | 1224.3 → 1203.6 | 933.9 → 935.9 | 547.8 → 542.8 | 0.979 (0.978–1.016) |
| [#522 PR](https://github.com/CristianNichifor/crank-lang/actions/runs/52998365836) Xeon 8573C | 2247.3 → 2175.6 | 1716.0 → 1711.6 | 998.8 → 986.4 | 0.967 (0.993–1.022) |
| [#522](https://github.com/CristianNichifor/crank-lang/actions/runs/53001131936) Xeon 6973P-C | 1682.3 → 1623.7 | 1292.2 → 1271.8 | 714.9 → 718.9 | 0.955 (0.987–1.082) |
| #522 Neoverse-N2 | 1817.6 → 1811.8 | 1409.4 → 1381.4 | 829.8 → 821.2 | 0.991 (0.986–1.007) |

Fresh answers matched. Each row and arm met 200 ms first navigation and
75 ms undo in 18/18 sessions, and 500 ms opening in 0/18. The slowest
candidate undo took 73.735 ms on the 8573C. Both #522 x64 formatter
ratios fell below the observed control range. ARM64 overlapped it.
The 15% formatter improvement remains open. Compare within each row
because the processors differ.

Across five additional dependency reopens with main still open and
importer reuse enabled, live bytes after close grew by 210–212 kB for
the formatter and 348–351 kB for KV from first to fifth close. Growth
after the second close stayed below 2.8 kB. Closing all files left zero
entries and importers, with about 2.41 MB and 3.25 MB respectively
including the server and reporting objects. Extend the cycle count
before drawing conclusions about longer sessions.

Next, split expression checking from symbol capture inside function
blocks. These took 350 ms on x64 and 364 ms on ARM64 in separate #522
formatter traces. In #517, all repeated source locations together cost
40 ms including first visits and potentially distinct specializations.
Check full diagnostics and time through first navigation on both hosts
before extending reuse.

## Follow-up on #514

The [x64 editor replay](https://github.com/CristianNichifor/crank-lang/actions/runs/52909274906)
compared `3e99c3f9c` with `6099b9e7c` on an EPYC 9V74. Each cell gives
base → candidate medians in milliseconds over five fresh sessions per
revision, with references requested first. Result parity passed.

| Project | Open | Edit diagnostics | First navigation | Undo diagnostics |
| --- | ---: | ---: | ---: | ---: |
| Formatter | 1,927.043 → 1,950.586 | 23.949 → 22.809 | 55.393 → 53.834 | 22.303 → 21.345 |
| Build tool | 1,440.581 → 1,459.098 | 66.114 → 66.026 | 75.859 → 75.927 | 59.388 → 59.602 |
| KV | 822.595 → 840.230 | 35.148 → 35.244 | 49.466 → 50.353 | 31.596 → 31.838 |

On each revision, 15 of 15 sessions met the 200 ms first navigation and
75 ms undo targets. None met 500 ms for opening. Opening medians rose
1.2–2.1%. These latency targets are advisory.

The [two-host follow-up](https://github.com/CristianNichifor/crank-lang/actions/runs/52914579965)
compared the same base with `fc09b6a0b` using five new sessions per
project and revision on each host. Both hosts passed parity. On each
host and revision, 0 of 15 openings, 15 of 15 first navigations and
15 of 15 undo diagnostics met their targets.

| Host and project | Open | Edit diagnostics | First navigation | Undo diagnostics |
| --- | ---: | ---: | ---: | ---: |
| EPYC 9V74, formatter | 1,813.666 → 1,898.632 | 21.645 → 23.104 | 51.602 → 54.492 | 20.315 → 21.228 |
| EPYC 9V74, build tool | 1,405.141 → 1,459.582 | 64.999 → 65.703 | 74.592 → 76.878 | 58.643 → 60.553 |
| EPYC 9V74, KV | 807.643 → 817.242 | 33.538 → 34.711 | 48.892 → 49.126 | 31.312 → 29.769 |
| Neoverse-N2, formatter | 1,850.128 → 1,903.462 | 23.902 → 23.922 | 57.455 → 57.555 | 22.737 → 22.852 |
| Neoverse-N2, build tool | 1,422.634 → 1,461.454 | 68.454 → 69.573 | 76.495 → 76.833 | 62.061 → 61.171 |
| Neoverse-N2, KV | 840.314 → 832.456 | 37.185 → 36.617 | 52.867 → 51.879 | 32.936 → 32.315 |

The edited entry now hands one private syntax copy to its importer
during the same refresh. Both still check the file. The build tool's
median undo rose by 1.910 ms on x64 and fell by 0.890 ms on ARM64.
Its slowest candidate undo took 60.990 and 62.812 ms respectively.
Neither host reproduced the EPYC 7763 misses in #508, even on the base.
There is no consistent speedup. Opening medians rose in five of six
comparisons. Repeat with a same-revision control and measure parsing,
copying and checking separately before extending reuse.

In the separate memory replay with importer caching enabled, closing
the edited dependency left no importer stores on either host. With
`main.crk` still open, live traced allocations for the driver and server
were 13,094,468 bytes on x64 and 13,094,448 on ARM64 for the formatter.
KV retained 9,143,602 and 9,141,979 bytes respectively. This replay
excludes allocations before tracing and measures a single close. Use
[repeated closes](../../tools/bench/profile_lsp_reference_memory.py)
to test for growth.

## Follow-up on #508

The [x64 editor replay](https://github.com/CristianNichifor/crank-lang/actions/runs/52895631371)
compared `bcc53a7e8` with `eec6b07a2` on an EPYC 7763. Each median
covers five fresh sessions per revision with references requested first.
Result parity passed. The latency targets are advisory.

| Project | Base open, ms | Candidate open, ms |
| --- | ---: | ---: |
| Formatter | 2,537.14 | 2,514.47 |
| Build tool | 1,914.98 | 1,897.32 |
| KV | 1,087.02 | 1,085.38 |

All opening medians missed 500 ms. Each revision met the 200 ms first
navigation target in 15 of 15 sessions and the 75 ms undo diagnostics
target in 10 of 15. The build tool missed every undo target on both
revisions, with a median of 82.17 ms on the base and 81.32 ms on the
candidate. Opening medians moved by less than 1% on this host. Repeat
on ARM64 and with a same-revision control before claiming a speedup.

Both instrumented formatter traces on each revision recorded 33 arena
fixed points, 624 function runs, 882 body passes, six state comparisons
and 220 summary updates. Tracking binding changes removed 882 table
copies per opening while preserving the pass counts. Arena time fell
from 209.10 to 198.36 ms in the ordinary trace and from 207.21 to
198.85 ms with references first. In the latter trace, total lowering
barely moved (943.5 to 942.9 ms) and module checking rose from 713.1
to 720.9 ms. These are single observations. Profile repeated checks in
the formatter parser and constants modules next (263.0 and 253.9 ms
inclusive on the candidate) and trace which modules a build tool undo
invalidates.

Over five timed native saves per lowering and revision, median incremental
save to running changed from 151.70 to 151.71 ms. The separate
[interleaved watch controls](build-watch.md) cover both architectures.
Neither watch measurements nor editor openings establish whether cold
compiler overhead stays within 1%.

## Follow-up on #499

The [x64 editor replay](https://github.com/CristianNichifor/crank-lang/actions/runs/52871180585)
compared `7a11c1b2b` with `e0aeb86cd` on an EPYC 9V74. Each opening
median uses five fresh sessions with references requested first. Neither
revision met the 500 ms opening goal. Both met the 200 ms navigation and
75 ms undo targets in all 15 sessions.

| Project | Base open, ms | Candidate open, ms |
| --- | ---: | ---: |
| Formatter | 1,805.77 | 1,810.78 |
| Build tool | 1,376.61 | 1,372.37 |
| KV | 783.67 | 783.24 |

The two instrumented formatter traces on the candidate supplied runtime
call edges for 933 of 933 bodies and recursion edges for 590 of 933. In
the references-first trace, mutual recursion took 7.55 ms against 13.75 ms
on the base, while liveness took 26.79 ms against 23.73 ms. Total lowering
took 691.76 ms against 693.79 ms. The opening medians changed by less
than 0.4% on each project, with no established overall improvement.
This replay had no ARM64 samples.

Arena provenance accounted for 152.24 ms of lowering in that trace,
including 46.2 ms in the formatter parser and 28.9 ms in constants.
The first-open profile now reports `notification.arena_work` by module.
It counts completed fixed points, function runs, passes through bodies
and loops, comparisons of binding state and changes to function summaries.
A comparison can end an iteration without replaying it. Use these counts
to distinguish a change in work per pass from a change in the schedule.

During one function run, bindings stay in the table and their provenance
can only grow. The analysis compares a counter of changes plus the table
length across each pass. The length accounts for a new binding even if
it carries no roots. Alias changes still invalidate earlier reads, and
the last pass still has to meet the work budget. Tests compare this
schedule with one that saves a copy of the complete table on each pass.

## Follow-up on #494

The [x64 editor replay](https://github.com/CristianNichifor/crank-lang/actions/runs/52771642300)
compared `735d339b6` with `e25aa02f6` on a Xeon Platinum 8573C. Over five
fresh references-first sessions per project, median opening changed from
2,157 to 2,154 ms for formatter, 1,680 to 1,673 ms for build tool and
953 to 963 ms for KV. Both revisions met 200 ms for navigation and
75 ms for undo diagnostics on all 15 sessions. Opening remains the gap.

The [private edit tests](https://github.com/CristianNichifor/crank-lang/actions/runs/52771642304)
recorded a sustained x64 median of 140.4 ms on an EPYC 9V45, with
135.2–203.2 ms across 18 KV store edits and reversals. The median met
150 ms on this host. In the separate six-round controls all 36 candidate
store requests met the 200 ms control threshold on each host. Median
edit and reversal times were 159.26 and 156.13 ms on a Xeon 6975P-C
and 114.69 and 113.34 ms on a Neoverse-V3. Both hosts left the 1% cold
overhead question unresolved. The different CPUs preclude attributing
the change from the #493 sustained median to compiler work alone.

### Cross-host repeat of #494

The [two-host replay](https://github.com/CristianNichifor/crank-lang/actions/runs/52775238575)
compared `735d339b6` with `b41ec21b4` on each runner. Opening medians
in milliseconds use five fresh references-first sessions per project.
Coverage counts the 15 candidate sessions per host.

| Host | Formatter | Build tool | KV | Navigation ≤200 ms | Undo ≤75 ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| Neoverse-V3 | 1,162 → 1,159 | 893 → 891 | 518 → 516 | 15/15 | 15/15 |
| EPYC 9V74 | 2,377 → 2,333 | 1,802 → 1,777 | 1,016 → 1,016 | 15/15 | 11/15 |

All four undo misses on the EPYC occurred on build tool. The slowest
candidate undo took 76.1 ms. The base also missed four times. No opening
median met 500 ms. Keep tracking the build tool on slower runners.

### Repeated call discovery on first open

The same run's separately instrumented formatter open spent 891 ms
lowering on x64 and 462 ms on ARM64. Arena provenance took 196 and
99 ms within those totals, and origins took 158 and 78 ms. Those
phases include both graph discovery and analysis. The timings alone
do not say how much a faster graph walk can save.

During specialization the compiler now records calls between functions
whose bodies need no concrete recheck. The mutual recursion check uses
those edges and walks every other body as before. After allocator and
match lowering, the binding walk records runtime calls for module
summaries. The origin analysis takes only edges to functions with
origin summaries. Arena provenance uses the complete runtime graph.
Verification repeats both walks independently. The compiler discards
the runtime edges before inserting drops.

In the first-open profile, compare the `recursion` and `runtime`
counts under `notification.call_graphs` for each document. The counts
include functions with no outgoing edges. The recursion check runs
only for programs with several functions and no earlier recursion
fault. A runtime capture can serve either summary pass, both or
neither. Use paired editor requests to measure latency separately.

## Follow-up on #493

The [x64 editor replay](https://github.com/CristianNichifor/crank-lang/actions/runs/52766954401)
compared `a32a05e83` with the PR test tree `eb2b82a3e` on a Xeon 6975P-C.
These are medians in milliseconds from five fresh references-first sessions
per project and revision. The total includes opening, the first edit and
both navigation requests in each session.

| Project | Open, base → candidate | First navigation | Total | Candidate undo |
| --- | ---: | ---: | ---: | ---: |
| Formatter | 1,519.4 → 1,515.6 | 64.3 → 48.9 | 1,604.2 → 1,585.4 | 20.2 |
| Build tool | 1,201.7 → 1,174.6 | 76.6 → 68.0 | 1,338.7 → 1,302.0 | 52.3 |
| KV | 705.5 → 692.2 | 54.1 → 45.3 | 791.5 → 769.4 | 27.9 |

All 15 sessions on each revision met both the 200 ms navigation target
and the 75 ms undo diagnostics target. The slowest candidate undo took
53.4 ms. Every opening median remains above 500 ms. Repeat on ARM64 and
check that reusing imports on consecutive opens preserves diagnostics
when a dependency has an unsaved change.

The [KV private edit jobs](https://github.com/CristianNichifor/crank-lang/actions/runs/52766954403)
measured store changes through hosted C emission. Each control job ran six
rounds against the base, then six with the same candidate on both sides.
Times are medians in milliseconds for 18 edits and 18 undos per revision.
The count covers both directions on the candidate.

| Runner | Edit, base → candidate | Undo, base → candidate | Within 200 ms | Cold change | Same-revision cold change |
| --- | ---: | ---: | ---: | ---: | ---: |
| ARM64 | 112.97 → 112.35 | 112.17 → 110.53 | 36/36 | −1.09% | 0.00% |
| x64 | 245.25 → 243.46 | 245.78 → 239.03 | 0/36 | −0.53% | −1.58% |

The 1% cold overhead target remains unresolved on both hosts. On the
x64 EPYC 7763, same-revision store changes ranged from −8.45% to +7.49%,
wider than the paired changes of −5.36% to +1.54%.

On a separate x64 runner (Xeon 6975P-C), paired store medians were
154.70 → 154.68 ms and 152.73 → 155.17 ms in opposite launch orders.
The sustained x64 job (Xeon Platinum 8370C) recorded 204.5 ms across
18 edits and undos (199.9–216.9 ms), above the 150 ms goal, with zero
correctness or coverage failures. In an instrumented
replay on the sustained runner, checking cost 60.4 ms on edit
and 60.1 ms on undo, more than twice the C generation cost in each case.
Profile checking first.

## Follow-up on #492

The [x64 watch and editor replay](https://github.com/CristianNichifor/crank-lang/actions/runs/52760704132)
compared `70307d3ef` with `6057e1315` on a Xeon 6975P-C. The base has
the same files as the #491 candidate. Each row gives medians in
milliseconds over five references-first sessions per revision.

| Project | Base open | Candidate open | Base navigation | Candidate navigation | Candidate undo edit |
| --- | ---: | ---: | ---: | ---: | ---: |
| Formatter | 1,471.9 | 1,486.6 | 61.5 | 62.5 | 19.0 |
| Build tool | 1,170.0 | 1,186.9 | 75.3 | 75.8 | 54.9 |
| KV | 687.6 | 700.9 | 130.2 | 53.7 | 28.2 |

KV first navigation took 59% less time on the candidate. The references
request alone fell from 129.7 to 53.3 ms. Across the full KV sequence
(open, edit, navigation, undo and navigation again), the median sum per
session fell from 912.0 to 847.7 ms. The incremental watch trial was
nearly unchanged at 108.47 versus 108.19 ms from save to running across
five samples.

Both revisions met 200 ms on all 15 first navigation samples. The same
base tree took 216.4 ms for KV on the #491 EPYC 7763 runner. Repeat on
a slower host to confirm the KV target and the build tool’s 75 ms undo
target. All three openings were slightly slower than their paired bases
and remained above 500 ms. In a separate formatter open, lowering took
611.2 ms and checking 445.0 ms. Start with arena provenance (145.7 ms)
and origins (104.9 ms), then measure opening and first navigation together
to catch work shifted to the first request.

## Follow-up on #491

The [x64 editor replay](https://github.com/CristianNichifor/crank-lang/actions/runs/52754176073)
compared `86cfdd6d9` with `f0d069079`. Each row shows medians in
milliseconds over five references-first sessions.

| Project | Base open | Candidate open | Base navigation | Candidate navigation | Candidate undo edit |
| --- | ---: | ---: | ---: | ---: | ---: |
| Formatter | 2,800.7 | 2,640.6 | 98.6 | 94.9 | 28.3 |
| Build tool | 2,022.3 | 1,981.2 | 121.4 | 118.1 | 87.9 |
| KV | 1,144.1 | 1,173.1 | 212.0 | 216.4 | 44.4 |

Both revisions met 200 ms on 10/15 samples. All five KV navigations
missed on each revision. Investigate KV first-reference work independently
of opening. Build tool undo still exceeded 75 ms. In a separate formatter
open, checking fell from 851.7 to 769.8 ms and lowering from 1,115.3 to
1,101.0 ms. Within lowering, arena provenance took 260.9 ms and origins
202.0 ms on the candidate. The lower operation counts in small tests did
not translate into large reductions for these two phases on this host.

[Compiler instruction counts](https://github.com/CristianNichifor/crank-lang/actions/runs/52754176135)
on imports fell 0.49% for checking, 0.25% for C emission and 0.25% for
Wasm emission. The [separate Wasm workload](https://github.com/CristianNichifor/crank-lang/actions/runs/52754176082)
recorded 7,999,992 fewer guest loads on sort and 1,596,692 fewer guest
instructions on log-summary. Split-once instruction counts stayed equal.
The median paired Direct / Clang guest time ratios were 1.209 for
sort, 1.205 for log-summary and 1.181 for split-once.

## Follow-up on #490

In the [x64 editor replay](https://github.com/CristianNichifor/crank-lang/actions/runs/52750859542)
for `5bde7ca48`, both revisions met 200 ms on all 15 first navigation
samples. Each row gives medians in milliseconds over five sessions.

| Project | Base open | Candidate open | Base navigation | Candidate navigation | Candidate undo edit |
| --- | ---: | ---: | ---: | ---: | ---: |
| Formatter | 2,386.0 | 2,363.4 | 83.0 | 83.0 | 24.9 |
| Build tool | 1,744.1 | 1,734.5 | 103.9 | 103.7 | 75.7 |
| KV | 1,003.8 | 1,011.7 | 185.8 | 187.6 | 39.3 |

All opening medians exceed the 500 ms goal. The build tool again missed
75 ms for undo. A separate instrumented formatter open spent 914.0 ms
lowering and 704.7 ms checking across 46 module checks. Arena provenance
(216.3 ms) and origins (163.7 ms) together account for about 42% of
lowering. Profile repeated visits in these passes and compare diagnostics
on programs with nested records, branches and loops before judging speed.

On the [imports workload](https://github.com/CristianNichifor/crank-lang/actions/runs/52750859413)
the compiler used 1.53% fewer instructions for Wasm emission, 0.18% more
for checking and 0.07% more for C emission. These measure compiler work.
Guest execution time is measured by the separate Wasm application job.

The [sustained KV replay](https://github.com/CristianNichifor/crank-lang/actions/runs/52750859469)
reported zero correctness or coverage failures. The 18 store edits and
reversals took 209.4 ms at the median (204.4–219.6 ms), above the 150 ms
goal. This is a separate host run from #489. In the instrumented pair,
checking cost 60.0 ms on the base and 61.5 ms on the candidate for the
store edit. Undo reversed the order at 63.2 and 60.9 ms. Candidate C
generation took 23.7 and 24.5 ms respectively. Prioritize checking and
repeat the paired comparison before attributing a change to the compiler.

## Follow-up on #489

The [x64 editor replay](https://github.com/CristianNichifor/crank-lang/actions/runs/52675575902)
compared `a21c47eb1` with `68091775e` in the same run. Both revisions
met 200 ms on all 15 first navigation samples. Opening still exceeds
500 ms on every project. The table gives medians in milliseconds over
five references-first sessions per project.

| Project | Base open | Candidate open | Base navigation | Candidate navigation | Candidate undo edit |
| --- | ---: | ---: | ---: | ---: | ---: |
| Formatter | 1,526.8 | 1,567.4 | 61.3 | 62.8 | 18.6 |
| Build tool | 1,174.0 | 1,218.9 | 76.1 | 77.8 | 56.2 |
| KV | 681.7 | 717.0 | 131.9 | 134.8 | 29.1 |

The candidate opened each project more slowly than its paired base.
Comparing the candidate directly to the prior run would suggest the
opposite. Keep the paired base and inspect lowering and checking first.
The [imports workload](https://github.com/CristianNichifor/crank-lang/actions/runs/52675575843)
also used more compiler instructions for checking (+1.02%), C emission
(+0.52%) and Wasm emission (+0.40%).

The [sustained edit replay](https://github.com/CristianNichifor/crank-lang/actions/runs/52675575733)
had zero correctness or coverage failures. Median KV hosted C emission
was 729.3 ms cold and 23.0 ms unchanged. Across 18 store edits and
reversals it was 162.5 ms (160.7–170.7 ms), still above the 150 ms goal.
This runner could not collect KV instruction counts.

A [second x64 replay](https://github.com/CristianNichifor/crank-lang/actions/runs/52677713453)
after a test-only edit ran on a Xeon Platinum 8573C. The first ran on a
Xeon 6975P-C. First navigation again met 200 ms on 15/15 candidate
samples, compared with 14/15 on the paired base. Candidate opens took
2,370.6, 1,743.1 and 1,006.4 ms respectively. The build tool's median
undo edit took 76.2 ms against a 75 ms target. Repeat across hosts
before treating either navigation or undo as settled.

Both replays recorded about 14.7 MB for the formatter and 9.4 MB for KV
with the importer store enabled after closing the edited dependency.
The importer count returned to zero. These are traced live Python
allocations including the driver, with `main.crk` still open. To check
retention across repeated closes and after the last document closes,
run `tools/bench/profile_lsp_reference_memory.py` with `--reopens 5`
and an output path. Keep tracing separate from latency measurements.

## Follow-up on #488

The [x64 editor replay](https://github.com/CristianNichifor/crank-lang/actions/runs/52670238925)
on `c38052c56` recorded five references-first sessions per project.
All 15 first navigation pairs met 200 ms on both revisions. The median
open times in ms were still above the 500 ms target.

| Project | #487 open | Candidate open | Candidate navigation | Candidate undo |
| --- | ---: | ---: | ---: | ---: |
| Formatter | 2,245.1 | 2,213.4 | 78.5 | 23.5 |
| Build tool | 1,668.2 | 1,655.9 | 98.4 | 72.2 |
| KV | 939.5 | 945.6 | 179.8 | 37.2 |

In a separate instrumented first open, formatter module work spent
861 ms lowering, 661 ms checking, 170 ms loading and 98 ms inferring.
The four most expensive files were parser, constants, messages and
declarations. Their costs include those phases. Use the phase breakdown
to pick compiler work and the module breakdown to select regression inputs.

Median incremental save to running was 123.1 ms against 130.1 ms on
the base. One replay cannot establish a lasting improvement. The
[compiler counters](https://github.com/CristianNichifor/crank-lang/actions/runs/52670238842)
on the imports workload changed by −0.69% for checking, +0.11% for C
emission and +0.05% for Wasm emission. The
[separate sustained KV schedule](https://github.com/CristianNichifor/crank-lang/actions/runs/52670238918)
took 162.2 ms across 18 store edits and reversals at the median
(159.9–169.9 ms). That misses the 150 ms goal despite the prior
126.7 ms result.

## Where the time goes

The [editor run](https://github.com/CristianNichifor/crank-lang/actions/runs/52610668376)
recorded five fresh references-first sessions per project in `editor.json`.
Each pair includes references and definition after a semantic edit. Opening
and editing are timed separately. The ranges below use those same sessions.

| Project | Open, ms | Pairs within 200 ms | Slowest pair, ms |
| --- | ---: | ---: | ---: |
| Formatter | 2008.6–2099.1 | 1/5 | 224.900 |
| Build Tool | 1393.0–1428.3 | 5/5 | 177.356 |
| KV | 815.9–868.2 | 4/5 | 201.628 |

In a separate formatter trace, collection overlapped 135.5 ms of a 180.0 ms
definition request. When references came first, collection in the idle
handler overlapped 122.0 ms of 193.8 ms. These are inclusive times from
individual profiles. Moving that wait to a different request would hide
the cost. Record the entire interval from open to both answers.

The [private edit run](https://github.com/CristianNichifor/crank-lang/actions/runs/52610668433)
covers checker, lowering and hosted C work. In the sustained x64 KV replay,
nine cold requests had a 593.8 ms median. Unchanged requests took 20.7 ms
at the median. The 18 store edits and reversals ranged from 134.7 to
154.8 ms, with a 139.9 ms median and a maximum retained size of 17.94 MB
for the KV run. In the separate six-round comparisons, all 36 candidate
store samples on each architecture met 200 ms. The slowest ARM64 sample
took 187.4 ms. This leaves less margin than on x64. Cold overhead within
1% remains unresolved against same-revision noise.

A separate instrumented pass on the new version of each file showed the
following costs. Do not add these to timings from other processes.

| Edit | Reused C bodies | Emitter setup, ms | C generation, ms |
| --- | ---: | ---: | ---: |
| Formatter options | 420/422 | 7.99 | 49.34 |
| Build tool messages | 233/235 | 22.25 | 52.50 |
| KV store | 175/177 | 11.13 | 16.60 |

The [native watch samples](https://github.com/CristianNichifor/crank-lang/actions/runs/52610668376/job/162799759800)
cover five saves to a 143-line program. Incremental medians were 16.2 ms
to C, 137.1 ms to publication and 138.0 ms to running. Fresh builds reached
running in 139.5 ms. The gap after C includes external tools, validation
and publication. These samples cannot isolate link time.

The [x64 compiler instruction report](https://github.com/CristianNichifor/crank-lang/actions/runs/52610668335/job/162799760321)
measures the complete Python helper in millions of simulated instructions.
Each column includes its own startup and front end. Guest runtime and
individual optimization passes require separate measurements.

| Input | Check | Emit C | Emit Direct Wasm |
| --- | ---: | ---: | ---: |
| Numeric | 371 | 612 | 1,272 |
| Graph analyzer | 1,646 | 2,524 | 3,806 |
| Collection imports | 567 | 936 | 1,179 |

## Proposed implementation batches

1. **Editor opening and first navigation.** In `tooling/lsp_server.py`
   measure `Server.collect`, `_idle` and `_run` against message arrival.
   Try one bounded deferral when a read-only lookup is waiting. Preserve
   forced collection, edit ordering, cancellation and close. Count repeated
   checks of the edited file in `lsp_store.py` and `lsp_index.py` before
   reusing a checked snapshot. Target 15/15 pairs within 200 ms on three
   independent runs and a 15% reduction in median formatter open time.
   Reject a change that shifts the delay to typing or increases retained
   memory after close.
2. **Cold compiler and private edits.** Split Python import, project
   discovery, parsing, checking, specialization and lowering in the paired
   runner. KV store checking alone took 35.5 ms on the profiled edit.
   Trace imported bodies with `tools/profiling/trace_kv_specialization.py`.
   Compare candidate reuse keys with fresh answers before enabling reuse.
   Change a trait, a capture, an imported declaration and a source position
   separately, then undo each change. Keep checks for diagnostics, ownership
   and canonical IR. Require cold overhead within 1% on the five projects
   after same-revision controls, private edits within 200 ms and KV retained
   memory below 20 MB.
3. **C output and native builds.** Split `CBackend.generate` into measured
   regions for signature construction, fragment validation and decompression,
   runtime selection, debug locations and final assembly. First target the
   largest repeated region on the two high-hit projects. Aim for 10% lower
   median C emission time. In `native_build.build_objects` and the backend
   separately time tool discovery, object validation, Clang, linking, cache
   publication and receipts. Include shared builds and foreign-only edits.
   Compare each emitted file and client result with a clean build. Keep
   same-stamp replacement, failed link and rollback tests.
4. **Direct Wasm compiler work.** Read-only passes now borrow scalar
   instruction sequences. Frame forwarding, promotion and merging give
   their edited rows to the next pass. The
   [marked frame test](../../tests/test_wasm_frame_cells.py) needs one
   decode across `_rewritten`, both with and without a retained debug
   frame. SIMD and atomic bodies still use a separate structural walk.
   Measure compiler instructions on real workloads and compare plain
   emission separately from emission with trap reports. Target 5% fewer
   compiler instructions on the affected workloads. Retain verifier and
   debug coverage and measure guest byte size, executed work and elapsed
   time independently.

## Counting Direct Wasm compiler work

Dispatch the [Wasm application evidence workflow](../../.github/workflows/wasm-application-evidence.yml)
with `compiler_work` enabled. After guest measurements, the workflow
writes `compiler-work.json` in the same artifact for sort, split-once,
log-summary and group-by. For each workload the
[profiler](../../tools/profiling/wasm_rewrite_profile.py) emits a plain
release module and a hosted module with trap reports. It compares each
instrumented emission byte for byte with an ordinary emission in the same
mode. Each emission starts with an empty decoder cache in the same
Python process. Other compiler caches can stay warm.

The report gives totals and per-pass counts. A missing counter means zero.

- `calls` and `changed` count invocations and changed bodies. The same
  function may pass through a rewrite twice. Input and output bytes count
  that traffic each time. `module_bytes` gives the final size.
- `scalar_decodes` counts fresh attempts, including rejected bodies.
  `row_hits` and `rejection_hits` count reuse of rows and refusals.
  `cached_rows` sums sequence lengths on successful hits. `handoffs`
  counts cache writes of already decoded rows.
- `scalar_rows` and `structural_rows` count successful decoder output.
  `repeat_decodes` and `repeat_rows` count a fresh successful decode of
  bytes previously decoded in the same mode during this emission. The
  profiler keeps those byte strings for comparison. Measure memory
  separately with profiling off.
- `copied_rows` counts entries copied into private mutable scalar lists,
  both by `decode()` and when a temporary join needs a writable list
  after inspecting shared rows. It excludes a pass's edits and slices.
  `unchanged_copied_rows` counts the subset copied inside rewrites
  whose output bytes match their input.
- `visits` counts calls to other compiler operations such as inlining,
  function removal, branch hints and verification. The innermost observed
  operation gets the decode counts. `other` holds the remainder.

For comparison with #510, sum decoder counters across the four inlining
scopes below. Their visits count different operations.

| Scope | One visit means |
| --- | --- |
| `inlining` | One inliner invocation. Only work outside the nested scopes stays here, such as decoding debug operands. |
| `inline_bodies` | Analysis of a function body. Rewritten callers can be analyzed again using rows already on the function, without a decoder request. |
| `inline_fragments` | One request to read the bytes of an expansion. Shared leaf sites can reuse a previous expansion without another request. A decoder cache hit still counts as a request. |
| `inline_tail_equality` | One attempt to move the byte comparator. Only successful moves need the comparator's instruction rows. |

### Compact call records experiment

The opt-in workflow runs three emissions per mode. Ordinary output is
the reference for both the observed control and a separate
[pruning trial](../../tools/profiling/wasm_pruning_profile.py). A byte
mismatch fails the report. The control keeps the original top-level
counters. The trial adds `compact_pruning` with its own `totals`,
`function_removal` and `counts`.

- At function definition, `available` and `available_rows` measure exact
  scalar cache matches. The lookup never populates the cache. Other
  definitions count as `missing` or `rejected`.
- In plain builds, the trial also records calls while encoding the final
  local indices. `tidy_matches` and `tidy_rows` count definitions and
  instructions matched by byte object identity, including over-budget records.
  A match can cover a cache miss. The cache counters remain independent.
- For bodies without source lines, the trial keeps call offsets, ends
  and targets for at most 512 bodies and 4,096 calls per emission.
  It retains no instruction rows. Missing records, changed bodies,
  source lines and exhausted budgets use the ordinary structural walk.
- `recorded` counts captured bodies. Only bodies reached during removal
  contribute to `reused`, `reused_rows` or `fallback`. Some might have
  hit the ordinary cache anyway. Compare fresh rows in both
  `function_removal` and `totals` against the control. Measure compiler
  instructions and memory separately before enabling reuse by default.

### Paired pruning costs

The same manual `compiler_work` dispatch also saves `pruning-pairs.json`.
Enable `include_arm64` to repeat on that architecture. The
[paired runner](../../tools/profiling/wasm_pruning_pairs.py) starts a fresh
Python process per arm with a fixed hash seed. It compares normal and
compact pruning on the same revision, separately for each program and
mode. Every module must match the ordinary SHA-256 from
`compiler-work.json`. Compact builds must reproduce its record counts.

- Four pairs alternate which arm starts. Wall time covers checking,
  lowering, emission and reading the module. Peak RSS in KiB covers
  the worker process including imports. Each trial pays for recording
  every call site and tracking coverage, including records that removal
  never consults. The rewrite pass observer stays off.
- Separate whole-process instruction samples include startup. Where
  hardware counters work, two pairs run in opposite orders. Otherwise
  Cachegrind counts one pair per mode on log-summary, the largest
  source of avoided rows in #537. Other counts remain unavailable.
- The artifact preserves raw samples and order. The job summary shows
  medians of compact/control ratios. Compare the same counter on the
  same architecture and repeat before changing defaults. A single
  Cachegrind pair estimates cost without establishing repeatability.

### First compiler counts on #500

The [x64 run at `39e4dd1ad`](https://github.com/CristianNichifor/crank-lang/actions/runs/52875399323)
used Python 3.14.0. Totals below cover all four programs. The original
`other` bucket included every stage outside the byte rewrites. The run
predates the finer attribution and repeat counters above.

| Mode | Fresh scalar rows | Of which in `other` | Rows copied by `decode()` | Of which in `join_temporaries` |
| --- | ---: | ---: | ---: | ---: |
| Plain | 98,820 | 96,394 | 40,277 | 34,700 |
| Trap reports | 107,668 | 107,555 | 5,929 | 0 |

The width-chain pass fetched cached rows 80 times in plain mode and 88
with trap reports. Checked byte reuse fetched them 41 times in plain
mode. Neither pass changed a body on these inputs. Both now require
two candidate patterns before scanning. Plain cell reuse decoded 464
single instructions, 374 in log-summary. It now constructs those local
access rows from the slot and the encoder's bytes. Moving field offsets
changed one of the 112 bodies it read, so it now waits for the first
edit before making a private prefix.

### Follow-up on #510

The [x64 run at `9d3fb90f7`](https://github.com/CristianNichifor/crank-lang/actions/runs/52901173680)
also used Python 3.14.0. The four program directories and bundled `base`
and `core` trees were unchanged since #500. Only sort produced matching
module hashes across both revisions in each mode. Its plain build went
from 69 to 65 scalar decodes and from 2,082 to 1,673 copied rows.
With trap reports it still needed 77 scalar decodes and copied zero rows,
down from 430. These runs span multiple compiler changes. They cannot
isolate the effect of #510 or establish a change in elapsed time.

The following counts cover all four programs at **#510 only**. Fresh
rows include repeats. A repeat means the decoder already saw identical
bytes in that mode during this emission. Different functions can share
the same bytes.

| Operation | Plain fresh rows | Plain repeats | Trap-report fresh rows | Trap-report repeats |
| --- | ---: | ---: | ---: | ---: |
| Inlining | 41,450 | 28 | 41,041 | 28 |
| Function removal | 24,772 | 0 | 29,482 | 207 |
| Branch hints | 23,467 | 8,322 | 28,020 | 9,458 |
| All operations | 97,534 | 9,034 | 106,504 | 9,869 |

### Branch location reuse and inlining on #520

The [x64 run at `cf4b48947`](https://github.com/CristianNichifor/crank-lang/actions/runs/52995093502)
used Python 3.14.0. The four program directories, bundled `base` and
`core` trees and compiler workload driver were unchanged since #510.
Only group-by and split-once produced matching module SHA-256 hashes
in each mode. Exclude sort and log-summary from the paired comparison.

| Matching module | Mode | #510 fresh scalar rows | #520 fresh scalar rows | #510 repeat rows | #520 repeat rows |
| --- | --- | ---: | ---: | ---: | ---: |
| group-by | Plain | 19,579 | 14,722 | 2,183 | 207 |
| group-by | Trap reports | 22,066 | 15,958 | 2,680 | 13 |
| split-once | Plain | 3,018 | 3,018 | 0 | 0 |
| split-once | Trap reports | 3,191 | 3,191 | 0 | 0 |

[Function removal](../../crank_lang/backends/shared/wasm_binary.py)
records each call immediately followed by an `if`, using the new callee
index and the offset of the `if` after renumbering. Encoding filters those
sites by the current failure-status set and walks bodies without a valid
record. [Tests](../../tests/test_wasm_branch_hints.py) compare repeated
encodings with a fresh walk and check source lines and hint bytes as
both an index and an offset shrink from 128 to 127.

Across all eight #520 emissions, branch hints requested zero decodes.
The group-by reductions of 24.8% and 27.7% exactly match the old hint
walk's 4,857 and 6,108 fresh rows. Split-once already needed zero hint
decodes. These receipts span multiple compiler changes. A
[separate test](../../tests/test_wasm_rewrite_profile.py) shows that
verification can inherit some of the work. The 5% compiler instruction
goal still needs paired measurements with profiling disabled.

The following totals cover **all four programs at #520 only**. Fresh
scalar rows include repeats. Visit counts changed with the inlining
breakdown and cannot be compared directly with #510.

| Operation | Plain fresh rows | Plain repeats | Trap-report fresh rows | Trap-report repeats |
| --- | ---: | ---: | ---: | ---: |
| Inline bodies | 27,342 | 10 | 28,656 | 10 |
| Inline fragments | 13,687 | 18 | 12,216 | 18 |
| Inline tail comparator | 252 | 0 | 0 | 0 |
| Function removal | 24,741 | 0 | 29,446 | 207 |
| All operations | 73,908 | 712 | 78,320 | 401 |

On #520, defer lazy edits in `join_temporaries`. Only 3,493 of
34,228 copied rows came from calls returning unchanged bytes. Weigh
those savings against tracking edits on the 95 bodies that changed.

### Inline row reuse and compact pruning on #525

The [#525 run at `c326da249`](https://github.com/CristianNichifor/crank-lang/actions/runs/53009890779)
produced identical compiler counts on x64 and Arm64. Both the control
and compact pruning trial matched ordinary output byte for byte for
all four programs in both modes on each host. The table gives **fresh
scalar rows per host**. The baseline uses matching module hashes from
[#523](https://github.com/CristianNichifor/crank-lang/actions/runs/53003659224)
except for plain log-summary, which matched
[#520](https://github.com/CristianNichifor/crank-lang/actions/runs/52995093502).

| Mode | Matched baseline | #525 control | #525 compact pruning |
| --- | ---: | ---: | ---: |
| Plain | 73,884 | 60,197 | 60,197 |
| Trap reports | 78,304 | 66,088 | 39,704 |

Unmarked inline expansions now build rows directly. The control's
reductions of 18.5% plain and 15.6% with trap reports exactly match
the earlier fragment decodes in each module.

**Keep compact pruning opt-in.** With trap reports, 170 of 230
definitions had cached rows. Pruning reused 75 records and fell back
46 times. Fresh rows during removal fell from 29,438 to 3,054, cutting
total fresh rows by 39.9% and scalar decode attempts by 9.5% (791 to
716). Measure paired compiler instructions, elapsed time and peak
memory before enabling this path. Row counts cannot verify the 5%
instruction goal.

### Plain call records on #537

The [x64 trial at `38925e0ea`](https://github.com/CristianNichifor/crank-lang/actions/runs/53045271582)
matched ordinary module bytes for all four programs in both modes.
Plain builds again had zero cache matches across 230 definitions.
Recording call offsets during [local renumbering](../../crank_lang/backends/direct_wasm/wasm_tidy.py)
captured 170 definitions. Pruning reused 67 records and walked 44
bodies normally. Fresh scalar rows during removal fell from 24,733 to
2,802. Across all passes, fresh rows fell 36.4% (60,197 to 38,266)
and decode attempts fell 7.6% (881 to 814). Trap-report totals matched
#525 at 66,088 control rows and 39,704 trial rows.

**Keep pruning opt-in.** Measure paired compiler instructions, elapsed
time and peak memory on both architectures. Include the cost of recording
calls for the 103 plain definitions whose records pruning never used.

### Avoid rewriting bodies the inliner has discarded

In the [#542 compiler profiles](https://github.com/CristianNichifor/crank-lang/actions/runs/53056327477),
each architecture recorded 170 plain bodies during local renumbering.
Pruning reused 67 records. The remaining 103 may include removals
decided after inlining, so that count is an upper bound for this sample.

The [emitter](../../crank_lang/backends/direct_wasm/direct_wasm.py)
now skips instruction rewrites only for functions the inliner has
already marked unreachable. It defines the original bodies in order.
Pruning still checks references and renumbers survivors. IR audits,
line tables and DWARF keep the complete rewrite sequence.

A [synthetic module](../../tests/test_wasm_rewrite_profile.py) with
an export and a table entry sends two bodies through the rewrite
pipeline instead of four and produces identical bytes. On the next hosted run,
compare `forward_frame_cells.calls` and total rewrite input bytes for
matching modules. Measure instructions and time separately.

## Cleanup and measurement rules

- Keep shared manifest checks in `semantic_dependencies.py` and C fragment
  types in `emission_fragments.py`. Delete an adapter only after finding
  every caller and comparing errors, output files, invalidation and recovery.
  Preserve the independent historical benchmark arms while they measure
  different cache policies. Record fallback counts separately from hits.
- Consolidate duplicate timing and revision checks behind one report reader.
  Reject reports with different inputs, flags, revision identities or missing
  samples. Keep raw observations, architecture, tool versions and run order.
  Run both arms on the same runner, alternate their order and repeat major
  wins on independent hosts. Report medians and ranges for small samples.
- Use Python's [import timing](https://docs.python.org/3/using/cmdline.html#cmdoption-X)
  and [collection callbacks](https://docs.python.org/3/library/gc.html#gc.callbacks)
  in attribution runs. Collect [allocation snapshots](https://docs.python.org/3/library/tracemalloc.html)
  separately from wall timing. Compare retained bytes after repeated edits
  and close with process peak RSS. An unavailable hardware counter stays
  unreported. Preserve the existing compiler and guest regression limits.

## Editor opening on #534

The [x64 replay](https://github.com/CristianNichifor/crank-lang/actions/runs/53035378624)
rotated six orders per project. These are medians in milliseconds. The
control ran the candidate again in a separate session.

| Project | Base | Candidate | Control |
| --- | ---: | ---: | ---: |
| Formatter | 1375.3 | 1371.4 | 1371.2 |
| Build tool | 1128.3 | 1127.9 | 1123.8 |
| KV | 668.5 | 665.1 | 666.0 |

All 18 candidate sessions met the 200 ms navigation and 75 ms undo goals.
None opened within 500 ms. The smaller number of declaration lookups
produced no clear opening gain beyond control variation.

After indexing enum constructors and shortening field searches, the
[#537 x64 replay](https://github.com/CristianNichifor/crank-lang/actions/runs/53042665527)
measured median openings of 1,742, 1,356 and 778 ms for the formatter,
build tool and KV against same-host base medians of 1,749, 1,392 and
791 ms. All 18 candidate sessions met navigation and undo goals. None
opened within 500 ms. Profile checking and lowering separately on both
architectures. Neither replay supplied ARM64 editor measurements.
