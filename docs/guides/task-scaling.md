# Measure native task scaling

Run [native task scaling](../../.github/workflows/task-scaling.yml) from GitHub Actions.
The workflow measures x64 and arm64 on separate hosted Linux machines. Each
job appends a table to its summary and uploads `task-scaling.json` with the
revision, runner image, CPU model, logical and affinity counts, kernel,
verified sums, workload sizes, raw wall times and derived metrics.

[The driver](../../tools/bench/task_scaling.py) reuses the functions from
[`tasks-parallel.crk`](../../benchmarks/tasks-parallel.crk) and substitutes a short
entry point for the standalone workload. Each scope spawns eight tasks
with distinct seeds and joins all eight. Each row uses a native release
build with either `task.sequential()` or `task.parallel(host)` and
`--threads` set to 1, 2, 4 or 8. The caller counts as one participant.

Each host builds five binaries. A one-character command-line argument selects
the workload. Digits select the first seven cases in table order, starting at
zero. The shared cases use `f` for fixed and `a` for adaptive, with `u` and `v`
for their uneven counterparts and `w` for uneven bounded. Tiny and coarse retain their
original work sizes. The selector and chunk helper change the generated code
and add argument handling to each process. Compare these cases within the
new run when assessing scheduling changes.

| Case | Scopes | Jobs per task | Rounds per job |
| --- | ---: | ---: | ---: |
| Tiny | 8,192 | 1 | 1 |
| Short | 4,096 | 1 | 64 |
| Medium | 1,024 | 1 | 512 |
| Long | 240 | 1 | 4,096 |
| Heavy | 64 | 1 | 16,384 |
| Coarse | 16 | 1 | 125,000 |
| Batched | 128 | 64 | 1 |
| Fixed | 1 | Variable, grain 64 | 1 |
| Adaptive | 1 | Variable, grain from participant hint | 1 |
| Uneven fixed | 1 | Variable, grain 64 | 256 for the first 1,024 jobs, then 1 |
| Uneven adaptive | 1 | Variable, grain from participant hint | 256 for the first 1,024 jobs, then 1 |
| Uneven bounded | 1 | Variable, adaptive grain capped at 128 | 256 for the first 1,024 jobs, then 1 |

Long ran 256 scopes before the bounded case was added. The smaller count keeps
the whole sweep below its 40-million-round limit. Compare its time per scope,
not its total time, with older runs.

In the default sweep, each binary runs once to warm up and three times per workload for timing,
rotating the starting row between passes. Every invocation must succeed and print the
exact sum computed independently in Python. Task errors propagate through
`main`. Compilation and the reference calculation happen outside timing.
Each run has a 15-second timeout within an eight-minute measurement budget.

## Read the results

Speedup divides the one-thread parallel median by the row median. Efficiency
divides speedup by the requested thread count. The sequential control
has no thread setting. Compare within one job, especially when eight threads
exceed the runner's available CPUs. There is no speed threshold.

For each of 2, 4 and 8 threads, `crossover_rounds` gives the smallest
unbatched sample that beats one thread and continues to win at every
coarser sample. A tie breaks that sequence. If even coarse fails to win,
the value is `null`. The sweep varies both the scope count and task size
to bound total cost. The observed crossover applies to those samples
on that runner. An isolated win can reflect noise.

The tiny and batched cases both run 65,536 one-round jobs with seeds
1 through 65,536. In batched mode each task handles 64 consecutive seeds
sequentially and adds their results, reducing scope count by a factor of
64. The driver requires equal job counts, rounds per job and verified
sums. For each executor setting, `batch_speedup` divides the tiny median
by the batched median. Values above one mean batching helped. The
crossover calculation excludes batched work.

### Compare CPU cost with elapsed time

Each Linux row records matching `samples_ns` and `cpu_samples_ns` for timed
invocations. The driver waits for one child at a time and takes the change
in Linux child user plus system CPU time across that invocation. It reads
the counters outside the elapsed time interval.

`median_cpu_ns` measures CPU cost across all threads. `cpu_per_wall` is the
median of the individual CPU time divided by elapsed time ratios. A value
of 2 means the process used two CPUs on average in the median sample by
that ratio. Compare this with speedup. If a shorter elapsed time costs
more CPU, that can matter when other jobs share the machine. Startup,
waiting, scheduling and teardown affect the ratio. It cannot tell which
workers ran.

### Compare shared batch grains

The fixed and adaptive cases each use one scope and eight tasks draining
a shared [work batch](../reference/work.md#choose-a-grain-from-a-participant-hint).
They process the same 65,536 one-round jobs as tiny. Fixed uses grain 64.
Adaptive uses the requested thread count, or one for the sequential control.
At 1, 2, 4 and 8 participants the experimental four-chunk heuristic gives
grains of 16,384, 8,192, 4,096 and 2,048 respectively.

Each run must print the expected grain and the independently verified sum.
`adaptive_speedup` divides the fixed median by the adaptive median at each
setting. Compare these two rows to isolate the grain choice. The batched
case above also changes scope count and avoids the shared cursor. Workers
may claim different amounts of work, so shared cases record `null` for
`jobs_per_task` and `rounds_per_task` and report `grain` on each row.
All shared cases are excluded from the crossover calculation.

### Compare grains on uneven work

The uneven cases repeat that comparison with the same 65,536 seeds and
grains, then add a bounded grain. The first 1,024 jobs run 256 rounds each
and the rest run one, for 326,656 rounds in total. The driver requires all
three cases to match in job count, `total_rounds` and verified sum. `uneven_adaptive_speedup` divides
the uneven fixed median by the uneven adaptive median at each setting.
`rounds_per_job` is `null` because it varies.

The expensive jobs hold about 80% of the rounds. Fixed grain spreads them
over 16 claims. Every adaptive grain in this sweep is at least 2,048, so
the first claim takes them all and one participant runs them. This layout
deliberately stresses coarse grains. It does not represent work whose
expensive jobs are scattered. Uneven work has about five times the rounds of
the uniform shared cases, so compare the uneven cases with each other.

The bounded case passes a maximum of 128 to
[`work.bounded_batch`](../reference/work.md#limit-the-claim-size-for-uneven-work),
which splits the expensive jobs over eight claims. `uneven_bounded_speedup`
divides the uneven adaptive median by the uneven bounded median. Values above
one mean the cap helped. Every adaptive grain here exceeds the cap, so this
case measures a grain of 128 at every setting. It does not show that 128
suits other workloads.

The `uneven_grain.rows` table compares all three policies at each
participant count, including the sequential control. Use `ns_per_scope`
to compare complete scopes and `largest_claim_share` to see how much
work a single claim contains. Per-claim and per-job figures divide the
elapsed time by the number of claims and jobs. They include parallel
execution and cannot measure dispatch latency in isolation.

### Compare where the expensive jobs sit

The default sweep puts every expensive job first. To compare that with
evenly spaced expensive jobs, choose `placement` in the workflow dispatch
or run the driver with `--placement` on a hosted
Linux runner:

`python3 tools/bench/task_scaling.py --placement --placement-repeats 40 --output task-placement.json --summary "$GITHUB_STEP_SUMMARY"`

The manual placement run replaces the sweep. It takes 40 timed samples per
row, rotating each executor into first position eight times. The six cases
and five settings take 1,230 invocations including warmups, within the same
eight-minute measurement budget. The driver reports `p95_ns` as the 38th
smallest wall time of 40. Compare this with the median and inspect the raw
samples before attributing a slow tail to scheduling. This percentile
describes complete process invocations, including startup and shutdown.
It cannot measure individual job latency.

Without `--placement-repeats 40`, the driver uses three samples and omits
p95. Pull requests keep the default sweep and its invocation count.

The placement build adds a `shared_spread` function and the selectors `x`, `y` and `z` to the generated
program. It measures six cases from the same five binaries: uneven fixed,
adaptive and bounded, each followed by its spread counterpart.

The spread cases keep the 65,536 seeds, the 1,024 jobs of 256 rounds and the
326,656 rounds in total. One expensive job starts every 64 jobs, so claims of
one size hold equal work. A fixed grain of 64 gives each claim one expensive
job. The sum differs from the uneven sum because other seeds get the
expensive rounds. Python computes each sum independently, and the driver
rejects a run where the two are equal.

The driver requires all six cases to match in jobs, rounds, scopes and drain
tasks. Within a placement it also requires the same sum and the same number
of pool-eligible sites. `placement.rows` has one entry per executor setting
and grain policy. `spread_speedup` divides the prefix median by the spread
median. Values above one mean the policy ran faster on spread work.
`largest_claim_share` shows how much of the work a single claim can hold in
each placement. The two placements use different drain functions, so compare
their pool-eligible site counts before reading the ratio.

### Compare caps before choosing one

The [#490 hosted run](https://github.com/CristianNichifor/crank-lang/actions/runs/52750859648)
measured the following four-participant times for a cluster of expensive
jobs at the start. Each time is the median of three process runs in ms.
The last column compares the capped policy against itself with one participant.

| Host | Adaptive | Fixed 64 | Cap 128 | Adaptive / capped | Capped 1T / 4T |
| --- | ---: | ---: | ---: | ---: | ---: |
| x64 | 2.945 | 2.281 | 2.263 | 1.30× | 0.83× |
| ARM64 | 3.157 | 1.299 | 1.344 | 2.35× | 1.52× |

In the [#491 run](https://github.com/CristianNichifor/crank-lang/actions/runs/52754176173),
cap 128 again beat adaptive at four participants, by 1.33× on x64
and 1.93× on ARM64. On x64 the capped median was 2.070 ms versus
1.656 ms with one participant. On ARM64 the one-participant samples
were 2.694, 2.584 and 1.502 ms. The apparent 3.25× speedup over that
noisy baseline needs a longer run.

With 65,536 jobs, adaptive grain 4,096 puts 265,216 of 326,656 rounds
in the first claim. A cap of 128 lowers the largest claim to 32,768
rounds (10.03%). Moving the same expensive jobs to every 64th position
would give every adaptive claim exactly 20,416 rounds (6.25%). Placement
alone can change which policy is worth trying.

The cap limits jobs per claim. A participant can take multiple claims,
and even a single job can dominate elapsed time. The 512 nonempty claims
at grain 128 versus 1,024 at grain 64 say nothing about the number of
failed compare-and-exchange attempts. The small x64 difference between
64 and 128 needs more samples.

On a revision containing the sweep, run the manual workflow with
`cap_sweep` enabled and `placement` disabled.

```sh
gh workflow run task-scaling.yml --ref dev -f cap_sweep=true
```

The driver option is `--cap-sweep`. It compares adaptive with maxima of
64, 128 and 256 on uniform, clustered and evenly spaced work. Each host
builds five binaries. Each of the 60 rows has one warmup and 40 timed
processes, for 2,460 invocations. The regular PR run stays unchanged.

In `task-scaling.json`, `cap_sweep` records the workload settings.
For each row, `paired_speedup_vs_adaptive` is the median of the 40
within-round ratios for that placement and executor. A value above one
favors the cap. Check `faster_than_adaptive`, p95 and CPU cost alongside
the median. Use the same policy with one participant to assess parallel
speedup. A cap can beat adaptive and still lose to one participant.

### What the 40-round sweep found

The [hosted cap sweep](https://github.com/CristianNichifor/crank-lang/actions/runs/52766079955)
at `a32a05e83` used four available CPUs per host. With the expensive jobs
clustered at the start, all three caps reduced median wall time at four
participants. Each win means the cap finished sooner than adaptive in
the same round. Times are milliseconds per process.

| Host | Policy | Median wall | p95 wall | Median CPU | Paired speedup | Wins / 40 | 1T / 4T |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| x64 | Adaptive | 2.734 | 2.805 | 1.998 | — | — | 0.60× |
| x64 | Cap 64 | 2.082 | 2.110 | 2.239 | 1.319× | 32 | 0.79× |
| x64 | Cap 128 | 2.069 | 2.112 | 2.209 | 1.327× | 31 | 0.79× |
| x64 | Cap 256 | 2.058 | 2.125 | 2.187 | 1.329× | 32 | 0.79× |
| ARM64 | Adaptive | 1.964 | 3.009 | 2.144 | — | — | 1.00× |
| ARM64 | Cap 64 | 1.295 | 2.362 | 2.409 | 1.514× | 37 | 1.51× |
| ARM64 | Cap 128 | 1.241 | 2.298 | 2.236 | 1.593× | 36 | 1.60× |
| ARM64 | Cap 256 | 1.223 | 2.343 | 2.180 | 1.595× | 34 | 1.60× |

Cap 256 had the lowest median wall time on both hosts. Cap 128 had
slightly lower p95 than 256 on both. With 40 samples, p95 is the 38th
ordered wall time, so repeat the trial before relying on small differences.
Each process includes startup and shutdown. Its CPU time sums user and
system time across threads. All caps used more median CPU for clustered
work than adaptive, and one participant was still faster on x64.

At four participants, cap 128 gave paired ratios of 1.004× on x64 and
0.980× on ARM64 for uniform work. With expensive jobs evenly spaced,
those ratios were 1.002× and 1.009×. Keep adaptive as a baseline for
these layouts. For clustered work, try both 128 and 256 with
`work.bounded_batch` and compare against one participant on the target
machine before choosing a cap.

### Compare JSONL scheduling

Run the [JSONL trial](../../benchmarks/task-jsonl/README.md) with
`gh workflow run task-scaling.yml --ref dev -f jsonl=true` on its own.
It compares the same caps against serial, single-worker indexed, adaptive
and byte-based partitioning. The three layouts have equal total bytes.
Use the paired total times to include index construction and partitioning
and the wall ratios to include process startup and input.

The [seven-policy run](../../benchmarks/task-jsonl/README.md#what-the-seven-policy-trial-found)
favored caps of 64 or 128 on the clustered input. The expanded trial
compares checked byte search with a byte loop and verifies identical
line offsets before timing both paths.

For a workload with adjacent long records, run
`gh workflow run task-scaling.yml --ref dev -f jsonl_clusters=true` alone.
The [placement trial](../../benchmarks/task-jsonl/README.md#cluster-placement-results)
moved the same expensive records through the batch. Cap 128 won all
288 paired warm comparisons when the long records fit in one adaptive
claim. Splitting them across two adjacent claims reversed the result
on x64 at 16,384 rows. Test a boundary shift as well as a heavy prefix.
Compare single-process wall time against serial for one-shot commands
and wall time per batch for a resident worker.

### Interpret pool eligibility

The driver reports the number of pool-eligible spawn sites from
[`crank effects`](../reference/function-effects.md#tasks). The static
cost model can keep small tasks on the caller. Here the kernel contains a
loop even for one round. The shared functions take an executor parameter,
so their sites can be eligible even when the caller uses the sequential
control. That control and the one-thread baseline always run on the caller.
Eligibility alone cannot tell how many workers ran.
Nanoseconds per scope divide the process median by the scope count, including
startup, scheduling, computation, joins, printing and shutdown. Treat tiny
results as a measure of the whole operation.
