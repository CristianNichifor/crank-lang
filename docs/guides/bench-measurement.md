# Benchmark measurement

Which benchmark numbers this project treats as evidence, and why.

## No dedicated runner

There is no spare machine or cloud VM for a quiet, self-hosted benchmark
runner (pinned frequency, turbo off, isolated cores). Every CI number comes
from shared GitHub-hosted runners, where neighbours, frequency scaling and
the host CPU model change from run to run. So the project gates on numbers
that do not depend on the machine, and reports wall time only as a direction.

## Deterministic: use as evidence

| Number | Produced by | Why it is stable |
| --- | --- | --- |
| Executed Wasm instructions and weighted cost | `tools/bench/bench_changed.py` (`benchmark changes` workflow), `tools/profiling/wasm_instruction_profile.py` | Counted by instrumenting the module; the same module and input give the same count on any machine. |
| Native executed instructions (`Ir`) | `scripts/bench_cachegrind.py` (`benchmark cachegrind` workflow) | Valgrind executes the binary on a synthetic CPU and counts every instruction. |
| Simulated D1 and LL cache misses | same | Cachegrind simulates a fixed cache (`--I1=32768,8,64 --D1=32768,8,64 --LL=8388608,16,64`), not the host's, so the result follows the program, not the runner. |
| Simulated branch mispredicts | same | A fixed simple predictor model (`--branch-sim=yes`). |
| Per-function totals | `cg_annotate` and `cg_annotate --diff` files in the artifact | Derived from the same counts. |
| Compiler instructions of a private edit | `tools/bench/benchmark_private_edits.py`, by hand | The processor counts user-space instructions of one process with a fixed hash seed. Repeated runs differ by well under 1%; other processors and Python builds differ more. |
| Artifact bytes and hashes | `tools/bench/bench_changed.py`, `tools/bench/benchmark_programs.py` | Pure functions of the compiler and source. |

These are model numbers. Fewer instructions and misses usually mean faster
code, but the simulated cache and predictor are not the real ones, and
Valgrind does not model out-of-order execution, SIMD width or memory
latency. A change that moves work rather than removing it (division into
multiplies, a table lookup into branches) needs the real machine to judge.
`tools/bench/bench_changed.py` already weighs slow Wasm instructions for that reason
(see its `--help`).

The binaries are built by the same toolchain (clang 22 from
`scripts/ci_bootstrap.sh`, Valgrind from Ubuntu 24.04) for both arms in one
job, so a toolchain change does not show up as a code change. Compare
numbers within one run, not across runs on different images.

## Noisy: direction only

| Number | Produced by | Why it is noisy |
| --- | --- | --- |
| Paired native timings | `bench_cachegrind.py timing` | Shared VM: other tenants, frequency scaling, turbo, migrations. |
| Paired Wasm and compiler timings | `tools/bench/bench_changed.py --samples N` | same |
| Competitor wall times | `benchmark competitors` workflow | same, plus different language runtimes |

`bench_cachegrind.py timing` alternates base and candidate binaries in ABBA
order within one job, takes the median of per-pair candidate/base ratios and
a bootstrap 95% interval. Pairing removes slow drift; it does not remove
bursts. The C port runs through the same protocol as a control: its two arms
are built from identical source, so its ratio should straddle 1. When the
control interval is wide or off 1, the job was noisy; disregard the timing
for that run. A timing claim worth publishing still needs a quiet machine.

### Native competitor resources and Cachegrind

After paired timing, each [competitor job](../../.github/workflows/benchmark-competitors.yml)
reuses its validated binaries for Crank, C, Rust, Go, Zig, Blood and Goose.
The [driver](../../tools/bench/competitor_counts.py) runs them serially
with regular-file stdin and `GOMAXPROCS=1`. Each launch includes startup
and exit. Its output, exit status and any expected final files must match
the oracle. These samples stay outside the timing ratios.

- For each size, three launches without Valgrind record Linux `wait4`
  counters. Compare peak RSS in KiB, user and system CPU time in
  microseconds, page faults and context switches within a host. Block I/O
  counts include captured output and can be zero on a cache hit.
- Linux ELF inspection records the interpreter and direct `DT_NEEDED`
  entries of each validated executable. This shows which loader and
  libraries the file requests. It cannot identify libraries loaded later
  or attribute a startup time to linking alone. Compare builds of the
  same program with identical inputs before changing a linker default.
- One Cachegrind run per medium input records instruction, cache and branch
  events. Cache and branch results are simulations. Runtime scheduling
  can change counts between launches.

The combined artifact keeps each group's `host.txt`, raw samples in
`native-metrics/metrics.json` and tables in `native-metrics/summary.md`.
Read unavailable reasons before comparing implementations. A missing tool
or a 60-second timeout can leave a metric unavailable. Incorrect output or
a missing report fails the job. No performance threshold applies to these
extra measurements.

### Paired native N-body trials

Changes to `benchmarks/programs/nbody/main.crk` or the C backend's
`backend.py` select the native N-body trial. Each revision builds its own
release executable. Both executables and the untimed C reference must match
the Python model's integer energies exactly, including the final newline.
The trial checks invalid input, zero steps and counts without a trailing
newline before timing. Each timed launch also checks status and both output
streams.

The paired workflow records 20 process-time pairs per size (1,000, 20,000
and 200,000 steps), switching the first revision every round. The JSON
includes the individual samples, order, median candidate/base ratio and
95% bootstrap interval. Small inputs include significant process startup.
Read the generated `module.c`, `build.json` and `program.asm` in the
artifact's `nbody/base` and `nbody/candidate` folders alongside the C
reference disassembly in `nbody/c`. The separate Cachegrind workflow
reports executed instructions on the medium input.

### Direct Wasm on x64 and ARM64

Changes to the Direct Wasm backend select group-by, binary-trees,
hash-mix, log-summary, split-once, sort and nbody on both hosts.
The paired workflow saves both revisions of each Wasm module.
For each large input it also alternates the candidate's Direct and
Clang modules for ten pairs. A Direct/Clang ratio below one favors
Direct on that host. Check the separate base and candidate timings
to see whether a backend change helped. Compare hosts separately.

### Experimental 64-bit reductions

Manually dispatch [paired application trials](../../.github/workflows/paired-optimization.yml)
with `magnitude64` enabled to compare two uncached builds of the same revision
on x64 and ARM64. This mode runs only the reduction probe. The checked build
uses ordinary slice addition. The experimental build first bounds the sum
of magnitudes in 128 bits and replays checked addition when needed.

Both builds must agree with a per-prefix integer oracle and produce identical
overflow diagnostics, including the source location. The probe checks signed
cancellation, signed minimum and unsigned maximum before timing. Each timed
sample scans 4,194,304 words across repeated calls at a fixed slice length.
The JSON artifact records input digests, eight balanced timing pairs per
length, whole-process Cachegrind instructions and binary and text sizes.
A paired speedup above one favors the experiment. Read each host separately.
Timing excludes input and one warmup, while instruction counts include both.

### Paired KV command trials

Changes to the KV commands, main program, store, record or checksum
module select small, medium and large mixed batches (2,000, 100,000
and 1,000,000 commands). The [paired workflow](../../.github/workflows/paired-optimization.yml)
alternates base and candidate across 20 native process-time pairs and
10 guest-time pairs for each of Clang Wasm and Direct Wasm. Compare
the median of the per-pair ratios with its 95% bootstrap interval.
A ratio below one favors the candidate. Dividing the two time medians
can give a different number.

Every launch starts with the same store for that size in a fresh directory.
Store setup and verification fall outside the clock. Each invocation checks
status, both output streams and the final files against the common model.
The trial also exercises missing keys, malformed commands, empty input and
a final command without a newline. The JSON records input and file digests,
stdout byte counts and digests, sample order and times.

Read the [KV results](../../applications/kv/README.md#batch-measurements)
alongside three independent checks.

- **File operations.** Separate native traces count calls for the medium
  batch and two compactions. Compare positional reads with writes, syncs
  and renames. The adjacent and disordered logs compact to the same bytes,
  but only adjacent live records can share one positional read.
- **Memory.** The Linux runner measures whole-process peak resident memory
  and minor and major page faults in three alternating pairs after timing.
  Compare small, medium and large separately. For example, the
  [#454 small KV sample](https://github.com/CristianNichifor/crank-lang/actions/runs/52458853063)
  had 448 minor faults for Crank and 157 for C. The old KV scanner
  explicitly filled 1,152 KiB even for tiny stores. That spans 288 pages
  at 4 KiB per page. The counters alone cannot attribute a fault to a
  specific allocation. Use the paired revisions to test this explanation.
  The additional `window-retained` and `window-slid` cases
  exercise a log with one live key and the same batch. One extra byte in a
  superseded value leaves less than a header of free space at EOF, so the
  scanner slides its buffer. The reported difference is retained minus
  slid within each revision. Both cases can reserve the same oversized
  index, so this difference cannot measure the cost of the index hint.
- **Instructions.** The [separate Cachegrind run for #454](https://github.com/CristianNichifor/crank-lang/actions/runs/52458853154)
  checks medium native user-space instructions. Fewer kernel calls can
  reduce elapsed time even when user-space work stays similar. Both
  instruction gates below still apply.

## Running it

In CI, `benchmark cachegrind` runs on pull requests to `dev` whose head
branch is in this repository (never from forks), on pushes to `dev` and
`bench/**`, and by hand. Its artifact holds `cachegrind.md`,
`cachegrind.json`, `timing.md`, `timing.json`, the raw Cachegrind
outputs and the `cg_annotate` files.

It gates on instructions twice. The job fails when any Crank release build
(`crank`) executes more than 0.1% more instructions (`Ir`) than
base (`candidate > base × 1.001`, compared exactly; exactly +0.1% passes).
The error and the `cachegrind.md` summary list each offending program with
its base and candidate counts. It also fails when a candidate release build
named in `MAX_C_RATIO` executes more than its limit times the instructions of
the candidate's C port: kv at 1.25x (`crank > c × 1.25`, exactly). The table
"candidate against its C port" shows that ratio for every program; the others
are report only. The C ports are never gated against their base.
D1 and LL misses and branch mispredicts are report only: they come from the
simulated model, so small moves in them say little about the code. Timing is
never gated. Override the threshold locally with
`--max-instruction-increase` (a fraction).

Locally (needs clang and Valgrind):

```sh
git worktree add --detach /tmp/base-tree origin/dev
python3 scripts/bench_cachegrind.py build --tree /tmp/base-tree --out /tmp/cg/base
python3 scripts/bench_cachegrind.py build --tree . --out /tmp/cg/candidate
python3 scripts/bench_cachegrind.py cachegrind --base /tmp/cg/base --candidate /tmp/cg/candidate --out /tmp/cg/report
python3 scripts/bench_cachegrind.py timing --base /tmp/cg/base --candidate /tmp/cg/candidate --out /tmp/cg/report
```

`build` uses the `medium` inputs by default (`--size`) and checks every
binary's output before anything is measured; Cachegrind runs check it again.

### Private edits

`tools/bench/benchmark_private_edits.py` measures edits that change only function bodies, against a
module store that stays in memory (`ModuleStore`, which `crank check --cache on` builds on). It covers
kv, the edit-reuse workload and a generated project of 5,000 lines, and takes about a minute and a half:

```sh
python3 tools/bench/benchmark_private_edits.py --json outputs/private-edits.json
python3 tools/bench/benchmark_private_edits.py --base /tmp/base-tree --projects kv
```

For each edit the report shows elapsed milliseconds, instructions when
the counter is available, and the modules checked again. It also covers
the cold check, an unchanged request and retained memory. An untimed
comparison with a fresh check exits with status 1 on a mismatch. The
default request ends after module checking. CI uses `--emit-c` to include
lowering and in-memory C emission, and checks the result against fresh
output.

Each request in `paired.json` has parallel arrays of elapsed time (`ms`)
and worker process CPU time (`cpu_ms`). The process clock counts user and
system CPU across all worker threads, including the two instruction
counter snapshots. Both clocks exclude explicit collection between requests.
The `paired-kv.md` table shows the medians in each round for unchanged
requests and for `store.crk` edits and reversals. The second round reverses
the launch order. Earlier reports without CPU samples still show elapsed time.

When elapsed time rises while CPU time holds steady, check for scheduling
delays or I/O waits. The gap alone cannot identify the cause. Concurrent
threads can also consume more CPU time than elapsed time. The 200 ms
store-edit target still uses elapsed time.
