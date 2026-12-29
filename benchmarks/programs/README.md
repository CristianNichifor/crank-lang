# Program benchmark methodology

The full [competitor workflow](../../docs/guides/ci.md#competitor-benchmarks)
requires **13 programs × 3 sizes × 9 timed implementations = 351 timing
cells**. Seven implementations run natively (Crank, C, Rust, Go, Zig,
Blood and Goose). Crank also runs as Clang Wasm and Direct Wasm. Each
cell contains repeated observations for a single program, input size
and implementation. This is the coverage requirement. Results belong
to a particular revision, toolchain and runner.

## Reproduce the comparison

Use a quiet machine. The workflow uses Python 3.14.0, Node 24.11.1,
LLVM 22 (including Clang and wasm-ld), Rust 1.99.0, Go 1.27.4,
Zig 0.17.1, Blood v0.0.25 and Goose v2026.6. For the full set use
Linux x86-64 with x86-64-v3 support and `/proc/self/fd`. The
[reference compiler setup](../../scripts/ci_bootstrap.sh) and
[Blood and Goose installer](../../scripts/ci_competitor_ports.sh)
record the compiler archive digests. Keep the unpacked distributions
intact so each compiler can find its runtime files.

From the repository root, with the installed compiler paths set in
`CRANK_BLOOD` and `CRANK_GOOSE` and the other tools on `PATH`, run
validation first. After it succeeds, measure using the same output
directory, workload selection and compiler paths.

```sh
set -e
zig version
python3 tools/bench/benchmark_programs.py validate --all-workloads \
  --blood "$CRANK_BLOOD" --goose "$CRANK_GOOSE" --output outputs/program-benchmarks
python3 tools/bench/benchmark_programs.py measure --all-workloads \
  --blood "$CRANK_BLOOD" --goose "$CRANK_GOOSE" --output outputs/program-benchmarks --samples 5
```

For a smaller run, replace `--all-workloads` in both commands with
`--workloads kv` or another selection from the table below.
The [two-program driver](../../tools/bench/benchmark_competitor_ports.py)
runs both phases for `hash-mix` and `split-once` with the full compiler
set. It accepts the same two environment variables or explicit paths.

```sh
python3 tools/bench/benchmark_competitor_ports.py --output outputs/ports --require-complete
```

The general [program driver](../../tools/bench/benchmark_programs.py)
enables Blood and Goose independently through their explicit path flags.
It includes Zig when available. `--all-workloads` selects workloads only.
With no workload selection the local driver omits `hash-mix` and
`split-once`, leaving eleven programs. It also skips KV with a diagnostic
when its requirements are missing. Explicit KV selection fails in that
case. KV requires Go 1.25 or newer for `os.Root.Rename`, a POSIX target
for Zig and either macOS or Linux with `/proc/self/fd` for the Node file
host. The pinned Blood executable requires the Linux host described above.

## Optional linear scaling check

The competitor workflow runs this check on the ports group after measurement.
To repeat it after validation, run the `linear` phase with the same selection, tools
and output directory. The selection must include `hash-mix`. For example,
after the full validation above run

```sh
python3 tools/bench/benchmark_programs.py linear --all-workloads \
  --blood "$CRANK_BLOOD" --goose "$CRANK_GOOSE" --output outputs/program-benchmarks
```

This checks only `hash-mix`. Each validated release engine receives
5,000,000 and 50,000,000 iterations as equal-width decimal counts on stdin.
The driver computes both four-value answers independently before timing
and checks every execution. One warmup per size precedes ten alternating
pairs per engine. Native time includes process startup. Wasm uses guest
time. The phase writes raw times, orders, paired ratios and a bootstrap
95% interval to `linear.json`, leaving the standard report unchanged.

The median paired T(10N)/T(N) is flagged outside the inclusive range
[8.5, 11.5]. Inspect startup costs, runtime tiering and host contention
before drawing conclusions. The ratio alone cannot prove that a compiler
retained every operation. Timing flags leave the exit status unchanged.
Output mismatches and invalid timings fail the run.

## Standard workloads

Each row has small, medium and large timed inputs. The workflow can run
the five groups on different hosts. All implementations of a given row
run on the same host.

| Group | Workload | What the reference checks |
| --- | --- | --- |
| kv | `kv` | [Mixed store commands](../../applications/kv/README.md#competitor-comparison), output, exit status and final files |
| config | `json` | Counts, character totals, number sum and depth for the supported JSON subset |
| config | `config-check` | [Configuration schema](../../applications/config_check/README.md#competitor-comparison), exact text diagnostics and byte limits |
| config | `nbody` | Five-body energy before and after the requested steps, scaled by a billion and truncated toward zero |
| trees | `packets` | Frame checksums, tag counts, payload bytes and a rolling digest over the wire data |
| trees | `binary-trees` | Stretch, repeated and long-lived tree checks against analytic node counts |
| trees | `sort` | Total and distinct counts, extremes and a digest over sorted distinct integers |
| logs | `word-count` | Printable ASCII words, distinct count, highest frequency and sum of squared counts |
| logs | `expressions` | Signed sum of expression lines generated from arithmetic trees, overflow and syntax errors |
| logs | `log-summary` | [Per-service totals](../../applications/log_summary/README.md#competitor-comparison), ordering and malformed lines |
| ports | `hash-mix` | Four 32-bit and 64-bit mixing results after 10,000, 200,000 or 2,000,000 iterations |
| ports | `split-once` | Counts, lengths and byte sums for 32, 2,048 or 32,768 binary lines split at the first equals sign |
| ports | `group-by` | Per-key aggregation, total, highest group sum and squared frequencies |

## Data and validation

The generator records its Python version and seed. Each case records
input length, SHA-256, expected output and exit status. Validation runs
every compiled implementation against the same cases, including boundary
inputs, plus a native Crank debug build. The interpreter checks a subset
selected by workload, size and step budget. A Wasm trap fails validation
even if the expected application status is nonzero.

The timed cases use the same stdin bytes across implementations. Log
summary also checks native file selection and usage errors outside the
timings. Config check times valid documents with varying whitespace.
The comparison covers its stdin and text-diagnostic mode. KV supplies
the same arguments and initial files in a fresh directory per launch.
The driver checks stdout byte for byte before recording its length and
digest, then verifies every final filename and digest. A malformed KV
batch can stop reading early. Other Wasm runs must consume all stdin.

`validation.json` records cases, checked outcomes, source hashes, build
commands, compiler versions, Blood and Goose executable hashes and
artifact sizes and hashes. Measurement verifies the validation inputs,
tools and artifacts before timing. Each timed result is checked outside
the clock. `report.json` retains raw samples, launch orders and paired
ratios. In these files `crank` denotes the native Crank release build
and `unified-debug` denotes the native debug build. Revalidate before
measuring a directory produced with older labels.

The archived December 4 report uses the current release label in its keys
and output paths. Its measurements, build options and artifact hashes
are unchanged. For the original paths and file digest, see the report
at revision `ba2a92909`.

## Runtime measurements

Each size starts with one untimed launch per implementation. The order
within each timed round is shuffled reproducibly. Native and Wasm runs
have separate rounds. Native uses 41 rounds each for small and medium,
then 21 for large. `--samples` controls Wasm rounds and build repetitions.
It accepts 5, 6 or 7 and defaults to 5.

- **Native** uses process wall time including startup, input, computation,
  formatting, output collection and exit. KV fixture creation and final
  verification are outside the clock. Filesystem work by the program
  itself remains inside. Small runs can be dominated by process startup.
- **Wasm** uses the first guest invocation in a fresh Node process and
  instance. Guest time includes synchronous host calls, byte copies,
  formatting and file operations. The [runner](../../tools/bench/benchmark_programs_wasm.mjs)
  records Node startup, adapter loading and input, module compilation,
  instantiation and guest time separately. The parent records total
  process time. V8 may still tier during execution with
  `--no-wasm-lazy-compilation`.

For each round, divide native process time by C process time or Direct
Wasm guest time by Clang Wasm guest time. The median of these paired
ratios gives equal weight to each round. The 95% percentile interval
resamples rounds 2,000 times with a fixed seed. It describes variation
on that runner. Five Wasm samples give limited precision. Compare like
metrics for the same workload, size and host.

## Builds and interpretation

After timing all programs in a group, the driver times full build commands
and three Crank operations separately. The latter cover the frontend
through typed IR, Direct Wasm binary and manifest generation in memory
from that IR, and Direct Wasm artifact generation including file writes
from that IR. The two Direct Wasm operations overlap. Adding their times
would double count generation.

| Native implementation | Build selection |
| --- | --- |
| Crank | `--release` with the normal native outputs |
| C | Clang C11 `-O3 -g` |
| Rust | Edition 2021, `opt-level=3`, overflow checks enabled |
| Go | `go build -trimpath` with the local toolchain |
| Zig | `ReleaseSafe`, baseline CPU, libc for expressions and KV |
| Blood | `build --release` from a fresh package directory with local toolchain selection |
| Goose | `build --offline --cc` with the selected Clang executable |

Compiler startup and normal output writes count toward command time.
Blood package staging happens before the timer. Go, Goose and Zig have
persistent per-output cache directories. Validation warms the filesystem.
Artifacts are measured as built, including any debug information. Different
libraries, buffering, allocation policies, runtime checks and linking
choices can all affect these measurements.

The [separate config arena and Zig build experiments](../../docs/guides/ci.md#separate-measurements)
use different inputs or build modes. Config arena covers five native
implementations and two Crank Wasm backends, with first and fourth guest
calls and separate peak RSS measurements. The program matrix has no
equivalent RSS comparison. Instruction counts, Wasm fuel and compiler
throughput also answer separate questions. The archived experiments
below describe their own revisions and sample counts.

## Paired scalar-local benchmark

With the archived foundation workload artifacts under `outputs/program-benchmarks/`, this comparison ran `benchmark_scalar_locals.py prepare`. The tool is no longer in the repository, because it builds a baseline from before the current command line. It is in the history, for example in commit `78d6b11`. Preparation checks input and artifact hashes against the December 4 foundation report. It extracts the frozen compiler sources from commit `8dd1293` into `outputs/scalar-locals/baseline-source/`, rebuilds the two baseline direct modules to verify byte-for-byte reproduction, and validates both revisions of each Wasm workload plus the candidate native executable against the complete output and status oracle. The candidate builds and reports go under `outputs/scalar-locals/`.

In a project quiet window, `benchmark_scalar_locals.py measure` took the samples. The two revisions share the input bytes, Node flags, driver and host adapter. Each fresh sample starts a new Node process and records the first guest call. Each warmed sample also starts a new process, checks three preliminary calls on the same instance and measures the fourth. Host input and output reset between calls. Large workloads use 15 fresh and 10 warmed samples per module. Small and medium use five each. The harness shuffles jobs within rounds. Group the fresh module-compilation observations by exact module SHA-256 across all three input sizes to see variation when Node receives identical bytes.

After guest measurements, the harness interleaves five samples of each compiler operation. Source to typed IR, direct emission from pre-lowered IR, and direct artifact writing from that IR have separate timers. Full compiler commands include Python startup, all requested outputs and any Clang invocations. The two candidate native commands differ only in artifact selection and output directory. Their ordinary outputs include C and metadata in both cases. Scheduling, filesystem caches and V8 tiering remain uncontrolled. [Paired measurement results](SCALAR-LOCALS.md)

## Error-result construction

The next experiment uses the scalar-local compiler as its baseline. See
[error-result measurements and reproduction](ERROR-RESULTS.md) for the frozen
comparison and [per-function profiling evidence](error-results-profile/README.md)
for operation counts and exploratory V8 samples. Instrumented counts and sampled
profiles are separate from the uninstrumented benchmark timings.
