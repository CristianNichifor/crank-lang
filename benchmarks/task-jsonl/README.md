# JSONL partition trial

Run `gh workflow run task-scaling.yml --ref dev -f jsonl=true` on its own.
The full hosted Linux experiment leaves scheduler defaults unchanged.
Each architecture produces a job summary and `task-scaling.json` in its
task-scaling artifact. The eight-minute collection budget includes the build.
Each invocation has a 15-second deadline.

On changes to this harness, [native correctness](../../.github/workflows/task-jsonl.yml)
checks seven selectors and six cancellation probes for each index builder
on each full-size layout on x64 and ARM64. An extra invocation compares
every offset. At 16,384 rows the three caps must produce 256, 128 and
64 claims respectively. The PR job also verifies repeated batches at
all three sizes below. It retains verification data without collecting
timing comparisons (81 original and 153 additional invocations per host).

## Comparing fresh and repeated batches

Run `gh workflow run task-scaling.yml --ref dev -f jsonl_sustained=true`
on its own. This trial uses 1,024, 16,384 and 65,536 rows on each of the
three layouts below. For each size and layout it compares serial,
adaptive and cap 128, crossing the byte loop and checked search with
one and eight batches per process. Serial repeats identical code for a
noise control. At 1,024 rows adaptive already claims 64 rows, so cap 128
also serves as a same-grain control.

Each process reads its input once. Each batch scores the same resident
bytes, recreating the line index and work batch for both parallel policies.
The initial index capacity stays at 16,385 offsets. Its growth at the
largest size contributes to preparation time. Every batch must match
the reference counts and both sums. A separate probe cancels after one
claim, verifies that prefix, then requires a complete second batch in
the same process. The driver also checks every offset at every size.

After one discarded round, the driver runs all six policy orders with
four balanced orders of the process and index combinations. This gives
24 paired rounds per layout and size, 2,745 processes per host including
verification. Compare the same policy within a round. A ratio above one
favors the row over the named control.

- **Single** times the sole batch of a new process. **First** times batch
  one of eight. **Warm** uses the median of batches two through eight
  within each process. Each batch total includes preparation and execution.
- **Wall per batch** divides the measured process wall time by its batch
  count, including batch one. The artifact records `outside_ns` as wall
  time less the sum of all timed batches. This includes process startup,
  reading stdin, printing, cleanup and harness overhead. Repeating also
  amortizes the input read and can keep data hot in cache.
- The artifact groups raw timings under `sizes`, then layout and `modes`.
  It keeps one statistical observation per process. The reported median,
  median absolute deviation and p95 use 24 observations per row. P95 is
  the 23rd ordered observation. Treat small differences cautiously.

Check the serial noise control and repeat on independent hosts. These
inputs model reuse of an in-memory batch. Fresh files or a continuous
stream can have different I/O and cache costs. Keep adaptive as the
default while comparing cap 128 on clustered workloads.

### What the sustained trial found

**Use checked LF search when building the index.** In the
[#530 run](https://github.com/CristianNichifor/crank-lang/actions/runs/53021770757)
on `98982b79b`, checked search beat the byte loop in all 864 paired warm
totals and 832 of 864 single-batch totals. This covers both parallel
policies, three sizes, three layouts and two four-CPU runners (Xeon
Platinum 8573C and ARM64 part 0xd49). Warm median paired speedups ranged
from 1.271× to 1.658× across those cases. The identical serial control
ranged from 0.996× to 1.013×. Both hosts passed the offset, count, sum
and cancellation recovery checks. The artifacts contain 23,328 measured
batches, grouped into 5,184 process observations.

For the clustered prefix, the table shows cap 128 with checked search.
Times are milliseconds. The first two ratios compare warm totals with
the same policy using the byte loop and with adaptive using search.
The last column compares wall time per batch with eight-batch serial.

| Host | Rows | Single | Warm | Warm p95 | Wall/batch | Warm vs loop | Warm vs adaptive | Wall vs serial |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| x64 | 1,024 | 0.200 | 0.100 | 0.102 | 0.335 | 1.403× | 1.000× | 0.660× |
| x64 | 16,384 | 1.219 | 1.043 | 1.094 | 1.368 | 1.614× | 1.221× | 1.860× |
| x64 | 65,536 | 4.923 | 4.254 | 4.295 | 4.971 | 1.583× | 1.212× | 2.028× |
| ARM64 | 1,024 | 0.191 | 0.071 | 0.078 | 0.207 | 1.310× | 1.003× | 1.210× |
| ARM64 | 16,384 | 0.858 | 0.660 | 0.714 | 0.899 | 1.567× | 1.556× | 2.821× |
| ARM64 | 65,536 | 3.036 | 2.541 | 2.561 | 3.125 | 1.577× | 1.598× | 3.103× |

Keep adaptive as the default. At the two larger sizes cap 128 won all
96 warm prefix comparisons against adaptive. On uniform and spread
inputs at those sizes the ratios ranged from 0.989× to 1.018×. At
1,024 rows both policies claimed 64 rows, yet the x64 uniform ratio
was 0.953×. Small differences can arise even with the same grain.

For short commands, compare whole-process costs. At 1,024 rows cap 128
lost to serial on single-process wall time across all three layouts on
both hosts. With eight batches it still lost on x64, but won on ARM64.
A warm processing win alone cannot establish a CLI speedup. Repeat on
independent hosts and fresh inputs before generalizing these crossovers.

### Replication on two four-CPU runners

[Run 53243541476](https://github.com/CristianNichifor/crank-lang/actions/runs/53243541476)
used `6d3ef4c2b` on a Xeon 6973P-C and an ARM64 runner reporting part
0xd49. The x64 CPU changed since #530. Compare policies within each run.
Checked LF search again won all 864 paired warm totals against the byte
loop and 840 of 864 single totals (832 in #530). Warm median ratios were
1.327–1.772×. The serial control ranged from 0.990× to 1.008×.

With checked search on the prefix layout, cap 128 again beat adaptive
in all 96 warm pairs at the two larger sizes. Each time below is in ms.
The first two ratios compare warm totals including index preparation.
The last two compare whole-process wall time per batch with serial using
the same process lifetime.

| Host | Rows | Cap 128 warm | Warm p95 | Warm vs adaptive #530 | Warm vs adaptive #589 | Single wall vs serial | Eight-batch wall vs serial |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| x64 | 1,024 | 0.080 | 0.085 | 1.000× | 0.996× | 0.351× | 0.660× |
| x64 | 16,384 | 0.895 | 0.922 | 1.221× | 1.171× | 0.981× | 1.965× |
| x64 | 65,536 | 3.819 | 3.966 | 1.212× | 1.199× | 1.424× | 2.070× |
| ARM64 | 1,024 | 0.069 | 0.073 | 1.003× | 0.991× | 0.864× | 1.267× |
| ARM64 | 16,384 | 0.635 | 0.647 | 1.556× | 1.555× | 1.312× | 2.822× |
| ARM64 | 65,536 | 2.477 | 2.500 | 1.598× | 1.577× | 1.854× | 3.086× |

At 16,384 and 65,536 rows the uniform and spread ratios against adaptive
ranged from 0.982× to 1.024×. Keep adaptive as the default. For a known
heavy prefix, test cap 128 against the actual input and process lifetime.
At 1,024 rows serial still won all six single-process wall comparisons by
median. With eight batches it won on x64 and lost on ARM64.

### Testing cluster placement

Run `gh workflow run task-scaling.yml --ref dev -f jsonl_clusters=true`
on its own. This separate experiment keeps the sustained trial unchanged.
It uses the same long and short records at 16,384 and 65,536 rows.
Only their placement changes. Each ID stays with its original message.

- Prefix starts the long block in the first adaptive claim.
- Midpoint starts it at the boundary between adaptive claims eight and nine.
- Straddle centers it on that boundary, splitting it evenly across two claims.
- Suffix ends it in the final adaptive claim.
- Spread puts one long record in every 64 rows as a control.

This separates a late expensive claim from a cluster split across claims.
Each case repeats the offset, count, sum and cancellation recovery checks,
then the 24 balanced rounds with both index builders and process lifetimes.
The ten cases use 3,050 invocations per host. The summary compares checked
search with cap 128 against adaptive. Inspect warm wins, p95 and wall time
alongside the serial control. The artifact includes `claim_bytes` in row
order per policy so the largest claim and its position can be verified.

### Cluster placement results

[Run 53256668909](https://github.com/CristianNichifor/crank-lang/actions/runs/53256668909)
measured `0f43d5f3a` with four available CPUs per runner. Both policies
used checked LF search. When one adaptive claim contained every long
record, cap 128 won **288 of 288 warm comparisons** and **287 of 288
whole-process comparisons with eight batches**. This held for the first,
ninth and last adaptive claims. It extends the prefix result in #530 and
#589 to clusters that start later.

Each cell is the median of 24 paired adaptive / cap 128 warm totals.
The totals include index preparation. Above 1 favors cap 128. Identical
serial code in the two index modes gave ratios of 0.996–1.007×.

| Host | Rows | Prefix | Midpoint | Suffix | Straddle | Spread |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Xeon 6975P-C | 16,384 | 1.211× | 1.234× | 1.215× | 0.922× | 0.982× |
| Xeon 6975P-C | 65,536 | 1.205× | 1.332× | 1.374× | 1.165× | 0.993× |
| ARM64 part 0xd49 | 16,384 | 1.542× | 1.595× | 1.438× | 1.063× | 1.002× |
| ARM64 part 0xd49 | 65,536 | 1.574× | 1.783× | 1.884× | 1.183× | 0.987× |

At 16,384 rows the long block occupied 256 records. Moving it across
the middle claim boundary reduced the largest adaptive claim from
1,087,488 to 565,248 bytes. The cap still produced a largest claim of
527,616 bytes but increased claim count from 16 to 128. On x64 the cap
won only 3 of 24 warm straddle pairs and raised p95 from 0.945 to 0.963 ms.
On ARM64 it won all 24. At 65,536 rows the cap won 22 of 24 warm straddle
pairs on x64 and all 24 on ARM64. With long records spread evenly across
claims it won only 24 of 96 warm pairs overall.

**Check the cost of the whole command.** On x64 with 16,384 rows, cap 128
lost to serial on single-process wall time by median in all four clustered
layouts (0.910–0.950×), even though it beat adaptive on three. With eight
batches per process it beat serial in those layouts (1.720–1.890×).
Keep adaptive as the default. Test a cap when one claim concentrates the
work, and check several alignments, batch sizes and host types before
choosing it for an application. These synthetic layouts use resident
input and a fixed long-record fraction.

### Varying cluster width at a fixed byte budget

Run `gh workflow run task-scaling.yml --ref dev -f jsonl_widths=true` on
its own. This follows up the 16,384-row straddle reversal above. All cases
have 16,384 rows, the same IDs and the same byte count as the uniform
control. Each short message has 16 bytes. The trial distributes 1,044,480
additional bytes across the long messages.

| Long records | Bytes per long message | Even spacing in rows |
| ---: | ---: | ---: |
| 128 | 8,176 | 128 |
| 256 | 4,096 | 64 |
| 512 | 2,056 | 32 |
| 1,024 | 1,036 | 16 |

Each width repeats midpoint, straddle and spread with identical records.
Midpoint fits all long messages inside one 1,024-row adaptive claim.
Straddle splits them evenly across two claims. At width 128 this also
splits them across two capped claims. Width 256 repeats the earlier trial.
Compare placement *within* a width before comparing widths, since changing
the length distribution can change parsing and line search costs.

Each host runs 12 cases and 3,660 invocations. The trial verifies row and
byte budgets before timing, then uses the same offset, sum, ordered sum,
claim count and cancellation recovery checks and 24 balanced rounds as
the placement trial. The summary shows cap 128 against adaptive and serial
for both single-process wall time and wall time per batch over eight
batches. Use the serial control to assess noise. The scheduler default
remains adaptive.

The [#604 width trial](https://github.com/CristianNichifor/crank-lang/actions/runs/53313532034)
found that cap 128 beat adaptive in all 144 warm midpoint pairs with
256–1,024 long records. Median paired speedups were 1.209–1.251× on
EPYC 9V45 and 1.596–1.742× on ARM64. At width 128 the entire midpoint
cluster still fit in one capped claim. Speedups fell to 1.003× and
1.051× respectively. Even spacing gave small opposite effects across
hosts. Test a cap when one expensive claim can split into useful pieces.

Include startup when choosing a policy. On x64, serial beat cap 128 on
median wall time for a single batch in all 12 cases. Across eight batches
cap 128 beat serial in every case (1.404–1.768× per batch). ARM64 favored
cap 128 over serial in both modes.

## Inputs and policies

In the original trial each layout has 16,384 LF-terminated JSON objects.
All layouts of a given size have the same IDs and total bytes. The uniform
control repeats message lengths of 79, 80, 80 and 80 bytes. The prefix
and spread layouts permute the same records. One in 64 messages is large
(4,096 bytes versus 16), giving 256 large messages in the original trial.
These messages either form a prefix or appear every 64 rows.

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

In the original trial, one warmup round precedes 42 measured rounds per layout. Within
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
