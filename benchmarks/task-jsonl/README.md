# JSONL partition trial

Run `gh workflow run task-scaling.yml --ref dev -f jsonl=true` on its own.
The full hosted Linux experiment leaves scheduler defaults unchanged.
Each architecture produces a job summary and `task-scaling.json` in its
task-scaling artifact. The eight-minute collection budget includes the build.
Each invocation has a 15-second deadline.

On changes to this harness, [native correctness](../../.github/workflows/task-jsonl.yml)
checks all seven selectors and six cancellation probes once per full-size
layout on x64 and ARM64. This is 39 invocations per host. The three caps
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

## Correctness and timing

Each policy looks up each object's final field and weights its numeric
ID by line length. Every invocation checks that sum, a second sum weighted
by one-based input position, the row count and the observed claim count.
Completion order can vary. A separate untimed invocation for each indexed
policy admits one claim, cancels remaining work, processes the admitted
prefix and tries draining the closed batch. The driver checks the exact
prefix length and both sums. This tests deterministic cancellation before
the remaining workers start. It does not measure cancellation latency.

For each layout, one warmup round precedes 42 measured rounds. Each policy
occupies each slot six times and follows each other policy seven times,
including transitions between rounds and from the final warmup invocation.
The artifact records the measured order. The three layouts together
use 921 processes including 18 cancellation probes. Total time includes
index construction, partitioning and execution after reading stdin. Wall
time also includes startup, input and exit. Component medians may not sum
to the median total. Claim bytes are predicted from input lengths. A worker
can take several claims, and bytes only approximate parsing cost.

Each speedup divides the control time by the policy time within each
round, then takes the median. Above one favors the row. The artifact
records total and wall ratios against serial, indexed, adaptive and cap
128. Wins count rounds with a strictly lower total than adaptive. Compare
like layouts on the same host and inspect p95 before choosing a cap.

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
