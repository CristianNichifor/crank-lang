# Equivalent configuration parser benchmark

This measures the [configuration application](../../docs/reports/config-format.md), not
a subset of its syntax or a checksum-only kernel. The seven compiled variants
are Unified native release, Unified direct Wasm, Unified Clang Wasm, C, Rust,
Go and Zig. The compiler is unchanged by this benchmark.

Each implementation validates the entire UTF-8 input first, checks the same
line grammar and diagnostic precedence, rejects duplicate `(section,key)`
pairs with a linear prior-entry scan ([config_linear.crk](config_linear.crk) in Crank), and stores owned decoded section/key/value
bytes in source order. Entry-table growth allocates a new table and relocates
descriptors; it does not clone child allocations. The checksum reads the stored
entries. Native runtimes, UTF-8 validation libraries, input buffering and
allocation mechanisms differ. Go uses GC and cannot recover ordinary heap OOM;
these are not identical-memory-runtime implementations.

## Run

From the repository root, with Python, Clang/wasm-ld, Node, Rust, Go and Zig on
PATH (versions actually tested are recorded in the results):

```sh
python3 tools/bench/benchmark_config.py verify --output-dir outputs/config-benchmark
python3 tools/bench/benchmark_config.py measure --output-dir outputs/config-benchmark --samples 5
```

`verify` builds all seven variants and checks all 217 unique parser oracle
vectors plus three generated workloads. It also checks three warmups and a
fourth call for each Wasm workload. It publishes no timing results. Independent
port tests add chunk boundaries, long owned fields, growth, exact input limits
and read errors:

```sh
python3 -m unittest discover -s tests -p test_config_benchmarks.py
```

`measure` repeats preflight, then uses five seeded randomized rounds with
independent build and execution ordering. Stop other project builds/tests
before running it. It writes `raw.json` and `report.md` in the output directory;
raw data includes exact commands, tool versions, source/artifact/input hashes,
all build/process/guest samples and separate peak RSS observations. Every guest
and native result, including warmups, must match the oracle. Sources, binaries
and verification inputs are rechecked after the run.

## Workloads and metrics

The generated inputs contain 32, 256 and 2,048 unique entries, changing section
every 32 entries. Values include UTF-8, escapes and varied lengths. The decoded
trees establish the expected counts and digest independently of parsing; the
Python grammar oracle cross-checks the rendered inputs. Input generation and
hashing occur outside timed intervals.

- Native process wall includes startup, input/output, parsing and cleanup.
- Wasm first-call guest time excludes Node startup, module compile and instance
  construction. Those are reported separately.
- Wasm fourth-call guest time uses a separate fresh process/instance with three
  checked warmups. Its process-wall measurement includes all four calls.
- Full build time includes the whole documented CLI invocation and artifact
  generation. OS and compiler caches are warm and unmanaged; Go/Zig may reuse
  compiler work. This is not a cache-cold clean-build comparison.
- Artifact bytes are unstripped as-built sizes, not normalized release sizes.
  Debug metadata and language runtimes differ.
- Current measurements require one separate large-input peak RSS observation
  per variant, using Linux `wait4` for the exact target child. Values are KiB
  for the whole process, including Node runtime and Go GC, not live parser heap.
  Wasm RSS uses a fresh process/instance and its first call. These runs are
  outside timed samples; unsupported platforms fail before timing starts.
  Existing archived records without RSS remain missing data; they are unchanged.

Ranges are observed min–max, not confidence intervals. Small process timings
can be dominated by startup and scheduling. Fourth calls may still include
Wasm tiering. Duplicate lookup is quadratic for every implementation, so these
results do not generalize to hash-based configuration parsers. There is no
machine-wide isolation or claimed explanation of V8 internals.

The release package remains a small [experimental source snapshot](../../docs/guides/mvp-quickstart.md).

The RSS collector is a small native C supervisor that starts before the target
and forks/executes it after the supervisor's own exec. This avoids inheriting a
large Python benchmark driver's resident-memory floor. The helper is compiled
and checked before benchmark builds/timed intervals; raw metadata records its
source/binary hashes and compiler command/version. Linux `ru_maxrss == 0` is
retained as a valid kernel-granularity observation; zeros are not selectively
retried or replaced. Source hashes include both collector sources and tests.

The measurement output preserves the collector executable and C source under
`rss-collector/`. Raw metadata retains the actual compile command and build
paths as well as persistent paths and source/binary hashes. Both the executed
collector and preserved files are rehashed before a report is accepted.
