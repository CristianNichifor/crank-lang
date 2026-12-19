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

## Private build for another program

To try the same guarded lowering on a hosted Crank executable, supply its
entry file and a dedicated output directory. This builds the executable
without running it.

```sh
python3 benchmarks/paired-file-read/build.py benchmarks/paired-file-read/main.crk outputs/guarded-build
```

The driver calls the native Python builder with `experimental_file_threads=2`
for this build only. Normal permission checks still apply. The private
option uses the existing bounded pool. Only statically eligible paired reads
can reach the guard. Use stable regular files and keep both descriptors
exclusively held until the pair returns. Concurrent reads can reorder
external observations such as access-time updates. Writes stay sequential.

In `build.json`, `guarded_file_reads` lists conditional candidates. The
untimed benchmark records actual worker reads. Missing read rights, failed
identity checks or aliases keep the pair on the caller. A one-thread budget, memory limit or unsupported
host omits the guarded path. The ordinary `crank build` command does not
enable this experiment.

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

## Single-worker handoff

The Linux-only `--handoff` experiment replaces the generic pool in a copy
of the guarded two-thread benchmark. It keeps both descriptor identity
queries and all compiler eligibility checks. Run after `run.py`.

```sh
python3 benchmarks/paired-file-read/attribute.py --handoff --completion --wall \
  --samples 25 --output outputs/handoff-wall
python3 benchmarks/paired-file-read/attribute.py --handoff --completion --cachegrind \
  --samples 5 --output outputs/handoff-ir
```

A single caller owns a slot for one pair. It offers the second task through
a request semaphore and runs the first locally. The caller can take back
the request if the worker has yet to claim it. Otherwise it waits for the
worker to post a separate completion semaphore after its final frame access.
Both semaphores live for the process lifetime. Setup failure, a busy slot
or refusal of the worker preserves source-order caller execution.

The report includes a separate untimed native observation of worker reads.
It cannot establish worker participation during individual timed or
Cachegrind runs. Compare elapsed times separately from user instruction
counts, which omit kernel synchronization costs. The handoff assumes the
benchmark's single pair call site and does not implement a general scheduler.

## Cancellation and guarded reads

[The private C harness](../../tests/support/cancel-file-pair.c) composes
the cancellation-aware read with the regular-file identity guard and the
existing native task group. Run it from the repository root with

```sh
python3 -m unittest discover -s tests -p test_cancel_file_read.py
```

[The pair helper](cancel.h) assumes two authorized held files and disjoint
borrowed buffers. An already observed stop or expired deadline avoids the
identity lookups. Each read checks the wake and deadline again, including
the second read on the sequential path. Both result slots survive until the
group joins. Errors are selected in source order without discarding a
successful byte count from either read.

Each frame can carry a positioned read. A regular file uses `pread` with
the captured offset, preserving the cursor even on a shared description.
An unrepresentable offset or a nonregular file fails that task without
waiting for input. A pair mixing an ordinary and a positioned read uses
the same held-file identity guard and caller fallback as two ordinary reads.

The harness signals cancellation during the identity query, between
sequential reads, while a worker is about to check its wake, and after the
worker's syscall has returned bytes but before it publishes them. It also
tests an interrupted read, deadline expiry, failed worker creation, aliasing
after descriptor reuse and repeated frame reuse. A regular-file syscall
already in progress can still block. Concurrent and sequential cancellation
can produce different prefixes of completed work. This experiment supplies
no new Crank scheduling rule and does not change compiler eligibility.
