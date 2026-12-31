# JSONL partition trial

Run `gh workflow run task-scaling.yml --ref dev -f jsonl=true` on its own.
The full hosted Linux experiment leaves scheduler defaults unchanged.
Each architecture produces a job summary and `task-scaling.json` in its
task-scaling artifact. The eight-minute collection budget includes the build.
Each invocation has a 15-second deadline.

On changes to this harness, [native correctness](../../.github/workflows/task-jsonl.yml)
checks seven selectors and six cancellation probes for each index builder
on each full-size layout on x64 and ARM64. An extra invocation compares
every offset. This is 81 invocations per host. The three caps
must produce 256, 128 and 64 claims respectively. The PR job retains
verification data without collecting timing comparisons.

## Inputs and policies

Each layout has 16,384 LF-terminated JSON objects, the same IDs and the
same total bytes. The uniform control repeats message lengths of 79, 80,
80 and 80 bytes. The prefix and spread layouts permute the same records
with 256 large messages (4,096 bytes versus 16). The large messages
either form a prefix or appear every 64 rows.

- Serial scans and processes records in one pass without an index.
- Indexed builds the line-end index and drains the four-participant
  adaptive claim plan on the caller alone. This isolates parallel
  scheduling from the cost of indexing.
- Adaptive and caps 64, 128 and 256 build the same index and have four
  participants claim contiguous rows with the indicated grain policy.
- Bytes uses the same index and ends a group at the first whole line reaching
  one sixteenth of the input size, rounded up. The last group may be short.
  Four participants claim one group at a time from at most 16 groups.

## Comparing line indexes

The byte loop checks each byte for LF. The candidate uses
[`bytes.index_of_from`](../../core/bytes.crk) to find each LF from the
previous end offset. Both append to the same kind of preallocated buffer.
An untimed check compares all 16,385 offsets element by element, including
the initial zero and the final input length. The driver also verifies
the record and byte counts.

Each round runs a complete seven-policy block for each builder in the same
policy order. Search goes first in odd measured rounds and the byte loop in
even rounds. Both blocks repeat identical serial code to show timing noise.
In the artifact, `policies` holds the byte loop and `search_policies` holds
checked search. The `vs_scan` ratios divide byte-loop time by search time
within the same round and policy. Read preparation, total and wall time
separately. Preparation includes partitioning and batch setup, so its ratio
does not measure the search primitive alone.

## Correctness and timing

Each policy looks up each object's final field and weights its numeric
ID by line length. Every policy run checks that sum, a second sum weighted
by one-based input position, the row count and the observed claim count.
Completion order can vary. A separate untimed invocation for each indexed
policy admits one claim, cancels remaining work, processes the admitted
prefix and tries draining the closed batch. The driver checks the exact
prefix length and both sums. This tests deterministic cancellation before
the remaining workers start. It does not measure cancellation latency.

For each layout, one warmup round precedes 42 measured rounds. Within
each builder's sequence, each policy occupies each slot six times and
follows every other policy seven times. Across the two interleaved blocks
each ordered pair occurs 14 times including the final warmup transition.
The artifact records both the measured order and which builder went first.
The three layouts together use 1,845 processes including 36 cancellation
probes and three index comparisons. Total time includes
index construction, partitioning and execution after reading stdin. Wall
time also includes startup, input and exit. Component medians may not sum
to the median total. Claim bytes are predicted from input lengths. A worker
can take several claims, and bytes only approximate parsing cost.

Each speedup divides the control time by the policy time within each
round, then takes the median. Above one favors the row. The artifact
records total and wall ratios against serial, indexed, adaptive and cap
128. Wins count rounds with a strictly lower total than adaptive. Compare
like layouts on the same host and inspect p95 before choosing a cap.

## What the paired line-index trial found

**Use checked LF search for indexed inputs like these.** In the
[#513 trial](https://github.com/CristianNichifor/crank-lang/actions/runs/52909209584)
on `3e99c3f9c`, search reduced median total time for all six indexed
policies on all three layouts on both four-CPU runners. It won 753 of
756 paired totals on x64 (AMD EPYC 9V45) and 755 of 756 on ARM64
(part 0xd84). The repeated serial control's paired total ratios ranged
from 0.998× to 1.004×. Both builders matched at all 16,385 offsets per
layout. Row counts, ordered and unordered sums, claim counts and
cancellation checks passed.

For cap 128, each time pair below gives **byte loop / checked search**
in milliseconds. Preparation and total are medians. P95 is the 40th
ordered total of 42. The speedups are medians of within-round ratios.

| Host and layout | Preparation | Total | P95 total | Total speedup | Wall speedup |
| --- | ---: | ---: | ---: | ---: | ---: |
| x64 uniform | 0.509 / 0.132 | 1.147 / 0.767 | 1.355 / 0.922 | 1.488× | 1.185× |
| x64 prefix | 0.481 / 0.134 | 1.162 / 0.810 | 1.287 / 0.918 | 1.449× | 1.107× |
| x64 spread | 0.485 / 0.147 | 1.187 / 0.846 | 1.281 / 0.966 | 1.436× | 1.130× |
| ARM64 uniform | 0.610 / 0.211 | 1.184 / 0.778 | 1.274 / 0.833 | 1.524× | 1.270× |
| ARM64 prefix | 0.590 / 0.209 | 1.151 / 0.766 | 1.290 / 0.803 | 1.503× | 1.257× |
| ARM64 spread | 0.592 / 0.208 | 1.154 / 0.774 | 1.269 / 0.819 | 1.499× | 1.260× |

On the x64 prefix input, search beat the loop on total time in all 42
rounds but on wall time in only 25. Independent wall medians even
reversed the ranking (2.504 ms for the loop, 2.993 ms for search).
Against one-pass serial, cap 128 with search reached 1.494× on total
time and 0.856× on wall time on this input. The corresponding ARM64
ratios were 2.747× and 1.903×. Keep serial as a control for short-lived
commands.

With search in both runs, cap 128 beat adaptive on the prefix by
1.135× on x64 and 1.469× on ARM64. On uniform and spread inputs the
ratios ranged from 0.996× to 1.012×. Keep adaptive as the default and
test 64 or 128 for clustered records. Retain the byte loop for paired
comparisons. The results cover one synthetic input size and one runner
per architecture. Both CPUs differ from the earlier #504 trial, so
compare index builders within #513 only.

## What the seven-policy trial found

The [#504 trial](https://github.com/CristianNichifor/crank-lang/actions/runs/52885040912)
on `6e744e9a8` measured the byte loop alone on two four-CPU runners, an
AMD EPYC 7763 and an ARM64 host (part 0xd49). Each layout contained
1,732,608 bytes. The table shows cap 128, including preparation. Times
are milliseconds and each ratio is the median of 42 paired comparisons.

| Host and layout | Median total | P95 total | vs adaptive | Wins vs adaptive | vs serial | Wall vs serial |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| x64 uniform | 2.245 | 2.268 | 1.001× | 21 | 1.087× | 0.858× |
| x64 prefix | 2.213 | 2.252 | 1.101× | 41 | 1.027× | 0.892× |
| x64 spread | 2.208 | 2.262 | 1.003× | 26 | 1.025× | 1.022× |
| ARM64 uniform | 1.317 | 1.385 | 1.005× | 26 | 1.759× | 1.373× |
| ARM64 prefix | 1.319 | 1.361 | 1.294× | 42 | 1.779× | 1.380× |
| ARM64 spread | 1.336 | 1.374 | 0.990× | 16 | 1.783× | 1.375× |

For clustered records, try caps of 64 or 128. Cap 64 gave 0.999× and
0.997× the paired speed of cap 128 on x64 and ARM64. Cap 256 still put
all 256 long records in one claim. Byte grouping reduced the largest
claim from 527,616 bytes with cap 128 to 111,294 bytes, yet beat cap
128 in only two x64 rounds and three ARM64 rounds. The other layouts
showed small differences between adaptive and cap 128. Keep the existing
scheduler default.

Check serial performance for short-lived tools. Cap 128 beat serial in
whole-process time in only 20 of 42 x64 prefix rounds and 30 of 42 ARM64
prefix rounds. Preparation consumed a median 48.7% and 43.8% of the
respective prefix totals. These observations motivate the paired index
trial above. Repeat on independent hosts before choosing a default.

## First hosted comparison

This earlier trial used four policies and a single checksum. Compare the
expanded policies within a new run because the scoring work has changed.

The [40-round run](https://github.com/CristianNichifor/crank-lang/actions/runs/52780151827)
on `edd7deec0` verified both layouts on each four-CPU host. Each speedup
is the median of paired serial / policy ratios including preparation.

| Host and layout | Adaptive | Cap 128 | By bytes | By bytes, whole process |
| --- | ---: | ---: | ---: | ---: |
| x64 prefix | 1.14× | 1.27× | 1.23× | 0.82× |
| x64 spread | 1.27× | 1.25× | 1.23× | 0.82× |
| ARM64 prefix | 1.40× | 1.78× | 1.71× | 1.38× |
| ARM64 spread | 1.75× | 1.76× | 1.74× | 1.36× |

For the prefix case, grouping by bytes reduced the largest claim from
1,087,488 bytes under adaptive scheduling to 111,294. Cap 128 still
finished sooner on both hosts. Every parallel policy lost to serial
on x64 when measuring whole processes. Keep the existing scheduler API.
