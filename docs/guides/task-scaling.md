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

Each host builds five binaries. A one-digit command-line argument selects
the workload in table order, starting at zero. Tiny and coarse retain their
original work sizes. The selector and chunk helper change the generated code
and add argument handling to each process. Compare these cases within the
new run when assessing scheduling changes.

| Case | Scopes | Jobs per task | Rounds per job |
| --- | ---: | ---: | ---: |
| Tiny | 8,192 | 1 | 1 |
| Short | 4,096 | 1 | 64 |
| Medium | 1,024 | 1 | 512 |
| Long | 256 | 1 | 4,096 |
| Heavy | 64 | 1 | 16,384 |
| Coarse | 16 | 1 | 125,000 |
| Batched | 128 | 64 | 1 |

Each binary runs once to warm up and three times for timing per workload,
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

The driver reports the number of pool-eligible spawn sites from
[`crank effects`](../reference/function-effects.md#tasks). The static
cost model can keep small tasks on the caller. Here the kernel contains a
loop even for one round. The shared function takes an executor parameter,
so its sites can be eligible even when the caller uses the sequential
control. That control and the one-thread baseline always run on the caller.
Eligibility alone cannot tell how many workers ran.
Nanoseconds per scope divide the process median by the scope count, including
startup, scheduling, computation, joins, printing and shutdown. Treat tiny
results as a measure of the whole operation.
