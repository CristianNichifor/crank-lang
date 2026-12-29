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

| Case | Scopes | Rounds per task | What to look for |
| --- | ---: | ---: | --- |
| Coarse | 16 | 125,000 | Does sustained computation benefit from more threads? |
| Tiny | 8,192 | 1 | How much does a short scope cost end to end? |

Each binary runs once to warm up and three times for timing, rotating the
starting row between passes. Every invocation must succeed and print the
exact sum computed independently in Python. Task errors propagate through
`main`. Compilation and the reference calculation happen outside timing.
Each run has a 15-second timeout within an eight-minute measurement budget.

Speedup divides the one-thread parallel median by the row median. Efficiency
divides speedup by the requested thread count. The sequential control
has no thread setting. Compare within one job, especially when eight threads
exceed the runner's available CPUs. There is no speed threshold.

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
