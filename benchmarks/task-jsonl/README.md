# JSONL partition trial

Run `gh workflow run task-scaling.yml --ref dev -f jsonl=true` on its own.
This hosted Linux experiment leaves scheduler defaults and PR sampling unchanged.
Each architecture produces a job summary and `task-scaling.json` in its
task-scaling artifact. The eight-minute collection budget includes the build.
Each invocation has a 15-second deadline.

The two layouts permute the same 16,384 LF-terminated JSON objects. The 256
large messages (4,096 bytes versus 16) form a prefix or appear every 64 rows.
Each policy looks up each object's final field and weights its numeric ID by
line length. The driver checks the sum and planned claim count on every run.

- Serial scans and processes records in one pass without an index.
- Adaptive and capped build an index of line ends and claim contiguous rows
  using four participants and either adaptive grain or a cap of 128 rows.
- Bytes uses the same index and ends a group at the first whole line reaching
  one sixteenth of the input size, rounded up. The last group may be short.
  Four participants claim one group at a time from at most 16 groups.

Each layout runs one discarded round to warm caches, then 40 rounds rotating
the first policy (328 processes in all). Compare paired speedups within a
layout and runner. Total time includes index construction, partitioning and
task execution after reading stdin. Wall time also includes startup, input
and exit. Reported medians are independent, so component medians may not sum
to the median total. Claim bytes are predicted from input lengths. A worker
can take several claims, and bytes only approximate parsing cost.

## First hosted comparison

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
