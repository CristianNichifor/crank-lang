# Paired regular-file reads

From the repository root, run:

```sh
python3 benchmarks/paired-file-read/run.py --samples 7 --output outputs/paired-file-read
```

This is a local experiment on Linux and macOS. The runner compiles the same Crank program twice with `--release --threads 2`, once with the default caller scheduling and once with the private experimental lowering enabled in the build process. It also compiles the sequential C twin with Clang `-O3`.

Each process opens two independent 32 MiB regular files and performs 128 pairs of 256 KiB reads, followed by one EOF read on each descriptor. The zeroed last-byte marker detects short reads, and each pair contributes three sampled bytes from each buffer to the same order-dependent weighted checksum. The input generator computes the expected result independently and records input hashes. All warmup and timed runs must match the complete expected output, `67108864 13553649`.

The runner warms each program once and interleaves subsequent process timings using a fixed shuffle seed. The times include process launch, open/close, allocation, reads, checksum and shutdown. Input generation, compilation, validation and worker instrumentation are outside the measured interval. Filesystem caches are warm and the machine remains in its normal configuration. The report records all samples, their variation, paired median ratios, command lines, CPU and compiler information, and source and binary hashes.

The separate untimed worker observation counts reads performed by a second worker without forcing it to run. This confirms whether the workload can use the pool. Actual participation varies with scheduling. On Linux, the repository’s `tools/icount.c` helper uses `perf_event_open` to count user-space instructions across the caller and inherited worker threads. These counter runs use the same interleaved order as the wall timing, after timing has finished. If this counter is unavailable, the runner collects Cachegrind `Ir` when Valgrind is installed. Cachegrind and native counts should be compared only within the same measurement method.

The executable output remains under the chosen directory. Results describe this specific workload and machine under a warm cache. Cold storage latency, other file sizes and general host-effect scheduling need their own measurements.

## Attributing executed instructions

After the benchmark produces its output directory, run the separate Linux-only counter experiment:

```sh
python3 benchmarks/paired-file-read/attribute.py \
  --benchmark-output outputs/paired-file-read \
  --output outputs/paired-file-read-attribution --samples 9
```

This recompiles copies of the benchmark's emitted C as whole units with identical `-O3` flags. The guarded version is unmodified. Three diagnostic versions retain the same frame-producing function body and alter only the dispatch helper. One runs the pool without the file guard, one requires the guard to succeed and then invokes both thunks on the caller, and one invokes both thunks on the caller without the guard. The default sequential Crank version supplies the direct-call control. The experiment checks that both inputs are the originally generated distinct regular files before and after the runs, and validates every counted output. These executables are diagnostic artifacts for these particular files only.

Compare the caller-thunk and direct-call controls to see the cost of the statically selected caller path. Compare the guard-and-caller and caller-thunk cases for identity-check user-space instructions. Compare the guarded and guardless pool cases for a guard estimate under worker scheduling. The difference between pool and caller cases includes pool initialization, task frames that escape to the pool, synchronization and scheduling, so these deltas are estimates rather than an additive function profile. Kernel work from `fstat`, read and synchronization syscalls is outside the user-space counter. Whole-unit compilation also differs from the original benchmark's release linking and stack-watch setup, so compare only the counts within this experiment.

## Completion publication experiment

After running `run.py`, use the following command on Linux with Valgrind installed.

```sh
python3 benchmarks/paired-file-read/attribute.py --completion --cachegrind --samples 5
```

The two additional variants modify only benchmark copies of the emitted C.
Both keep the identity guard. In `published`, the worker publishes state 2
with a release store as its last frame access, before taking the pool lock
to broadcast. The caller checks completion with an acquire load. The earlier
`ended` flag remains for trap ordering and cannot authorize frame reuse.
The lock still protects queue claims and condition-variable notifications.

In `published-fast-join`, when exactly one task was queued, the caller can
return immediately if it observes completion or finishes the task itself
after removing it from the queue. Otherwise it uses the usual locked join.
Compare both variants to `guarded` within the same run. Cachegrind serializes
thread execution and changes scheduling. Its instruction counts cannot
establish a native speedup or predict how often a worker wins the race.

For native elapsed time on Linux or macOS, use a separate output directory
to preserve the instruction-count report.

```sh
python3 benchmarks/paired-file-read/attribute.py --completion --wall --samples 21 \
  --output outputs/paired-file-read-wall
```

This runs the same whole-unit controls in shuffled order after a validation
warmup. The `wall_ns` samples include process startup, worker initialization
and exit. Compare distributions within one run. Scheduling and filesystem
cache variation can exceed the difference between completion variants.
