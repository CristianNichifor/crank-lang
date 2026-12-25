# Program benchmark methodology

From the repository root, run `python3 tools/bench/benchmark_programs.py validate`. After the workers finish building and testing and the coordinator confirms a quiet window, run `python3 tools/bench/benchmark_programs.py measure`. Both commands accept `--output DIR` and must use the same directory. The default is `outputs/program-benchmarks/`. Measurement accepts `--samples 5`, `6`, or `7`; five is the default.

## Data and validation

The generator uses a recorded Python version and fixed seed. Expression lines are rendered from four arithmetic trees. Python computes their expected signed sum from the operands independently of any parser. Packet input contains all three tags and variable-size binary payloads. The generator produces each frame checksum, then independently computes tag counts, payload bytes and a rolling digest over the entire wire stream, including headers and trailers. Each size has its own generated input. The report records its byte length, SHA-256, exact expected stdout and status. Re-running the generator reproduces the bytes.

All compiled programs receive the same stdin bytes. Before timing, the harness checks the complete output and exit status of Unified native debug/release, release Clang Wasm, direct Wasm, C, Rust, Go and installed Zig. Cases include malformed input after valid data, overflow, empty input and format boundaries. Unified's interpreter also checks inputs up to 2 KiB with a 200,000-step budget. A guest trap fails validation even when the expected application status is 1. `validation.json` records every checked outcome, source hash, build command and artifact size/hash. The measurement phase verifies this record before launch and rechecks every timed result outside its timer.

## Runtime measurements

Each workload runs sequentially, one input size at a time, native and Wasm apart, so that only like runs share an order. One unmeasured run comes first, then each round runs every implementation once in a new, reproducible order. Compare implementations by the median of the per-round ratios. `NATIVE_ROUNDS` sets the native rounds per size, `--samples` those of Wasm. Dataset construction is outside the timers. Native process timings include launching a new executable, delivering input over a pipe, reading and processing data, formatting and collecting stdout, and process exit. The executables use their normal stdin readers and allocators. The expression C port uses a fixed buffer. The Unified runtime reads dynamically, so large-input differences include buffering and allocation as well as parser work.

The Node runner launches a new process for each invocation of either Wasm build. It records process start to driver entry, adapter loading and binary/stdin reads, `new WebAssembly.Module`, production host instantiation of that compiled module, and the `uni_run` guest call. Guest time includes the synchronous read/write callbacks, data copies and numeric formatting. The parent records total process wall time, including the driver's JSON response and exit. `--no-wasm-lazy-compilation` is used for both backends; V8 may still tier during execution. Compare guest times to each other, and native process times to each other. Small native timings can be dominated by process launch.

## Builds and interpretation

All runtime samples finish before timed builds begin. In-process Unified measurements cover source resolution/checking/lowering to typed IR, direct binary/manifest generation from that IR, and direct artifact generation from that IR including file writes. Full command wall times include startup and normal outputs. A Unified native build generates C, metadata, a shared library and an executable. Full Clang Wasm builds generate C/metadata and link the module; direct Wasm builds emit binary/metadata without Clang.

Unified native release and the standalone C port use Clang -O3 with debug information; Unified also passes `-ffp-contract=off -fno-fast-math`. Rust uses opt-level 3 and signed overflow checks. Clang Wasm builds stay at -O2. Go uses its normal optimizing compiler. Zig uses ReleaseSafe. The expression Zig port links libc. Validation also builds Unified native debug at -O0. Sizes are as-built file sizes, including emitted debug information and each runtime's link choices. Compiler commands, versions and artifact sizes are in the report.

Validation preconditions the filesystem. Go and Zig use persistent build caches under the output directory, including during timed builds; a full command can be a cache hit. The benchmark makes no cold-cache or isolated compile/link claim. The machine is left in its normal configuration. Report medians and raw sample times together: frequency scaling, scheduling and background load can affect small differences. Results describe these programs, inputs, safety settings and toolchains on this machine.

## Paired scalar-local benchmark

With the archived foundation workload artifacts under `outputs/program-benchmarks/`, this comparison ran `benchmark_scalar_locals.py prepare`. The tool is no longer in the repository, because it builds a baseline from before the current command line. It is in the history, for example in commit `78d6b11`. Preparation checks input and artifact hashes against the December 4 foundation report. It extracts the frozen compiler sources from commit `8dd1293` into `outputs/scalar-locals/baseline-source/`, rebuilds the two baseline direct modules to verify byte-for-byte reproduction, and validates both revisions of each Wasm workload plus the candidate native executable against the complete output and status oracle. The candidate builds and reports go under `outputs/scalar-locals/`.

In a project quiet window, `benchmark_scalar_locals.py measure` took the samples. The two revisions share the input bytes, Node flags, driver and host adapter. Each fresh sample starts a new Node process and records the first guest call. Each warmed sample also starts a new process, checks three preliminary calls on the same instance and measures the fourth. Host input and output reset between calls. Large workloads use 15 fresh and 10 warmed samples per module. Small and medium use five each. The harness shuffles jobs within rounds. Group the fresh module-compilation observations by exact module SHA-256 across all three input sizes to see variation when Node receives identical bytes.

After guest measurements, the harness interleaves five samples of each compiler operation. Source to typed IR, direct emission from pre-lowered IR, and direct artifact writing from that IR have separate timers. Full compiler commands include Python startup, all requested outputs and any Clang invocations. The two candidate native commands differ only in artifact selection and output directory. Their ordinary outputs include C and metadata in both cases. Scheduling, filesystem caches and V8 tiering remain uncontrolled. [Paired measurement results](SCALAR-LOCALS.md)

## Standard workloads

`nbody`, `binary-trees` and `word-count` broaden the comparison beyond the two
parsers. Each has a Uni program under `examples/` and C, Rust, Go and Zig ports
here; select workloads with `--workloads` (validate and measure must match).

- **nbody** (`benchmarks/programs/nbody/main.crk`): Benchmarks Game five-body simulation, f64 math and
  `float.sqrt`. Stdin is the step count (1 to 9 digits, optional LF, at most 100,000,000).
  Prints the energy before and after, times 1e9 truncated toward zero. Python
  recomputes both with the same operation order; the C port disables FP contraction.
- **binary-trees** (`benchmarks/programs/binary-trees/main.crk`): Benchmarks Game output over a
  per-tree index arena (preorder nodes, child 0 means none), since the language has
  no recursive owning types. Stdin is the maximum depth, 4 to 20. Checks are computed
  analytically by the oracle.
- **word-count** (`examples/word-count.crk`): counts whitespace-separated words
  (bytes 33 to 126; space, tab, CR, LF separate; any other byte is an error) with
  a hash map. Prints the word total, distinct words, highest count and sum of
  squared counts.

In `word-count` and `group-by`, Rust, Go and Zig use the hash map of their
standard library with its default hash function. C has none, so its port has an
open-addressing table with the hash function of `core:map` and 32-bit key places.
The gap to C is therefore one of generated code and table layout; the gap to the
other three is also one of library design.

Invalid input prints `error` and exits 1. The interpreter checks only the small
and error cases. `tests/test_standard_programs.py` validates every engine and port
on all cases except the medium and large sizes.

## Error-result construction

The next experiment uses the scalar-local compiler as its baseline. See
[error-result measurements and reproduction](ERROR-RESULTS.md) for the frozen
comparison and [per-function profiling evidence](error-results-profile/README.md)
for operation counts and exploratory V8 samples. Instrumented counts and sampled
profiles are separate from the uninstrumented benchmark timings.
