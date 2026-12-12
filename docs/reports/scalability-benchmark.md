# Compile scalability experiment

`tools/bench/benchmark_scalability.py` generates deterministic synthetic arithmetic spread
across modules at approximately 10k, 50k and 100k source lines. Workers call one
shared generic identity function, keeping specialization count bounded even at
400 modules. This workload probes compilation with growing source and import
counts. It does not model a tokenizer's runtime performance or allocation cost.
A separate small correctness control actually scans bytes into owning token
records containing `Buffer(u8)` values, reads those records, and checks a Python
oracle on native, direct Wasm and Clang Wasm.

Verification builds and executes **every selected size** on all three engines
for a sequential cold / unchanged / leaf-body / public-interface edit sequence.
All four builds use the same source paths and output/cache directories. The
leaf edit changes an actual arithmetic literal; the public edit changes both a
function signature and its caller and adds seven to the result. Both have
independently calculated, changed checksums. Cold native objects must all be new;
unchanged native objects must all be reused. Other invalidation receipts are
recorded without assuming a particular compiler invalidation strategy.

```sh
# Commit the compiler/harness and ensure the checkout is clean before this pair:
python tools/bench/benchmark_scalability.py verify --output /tmp/scalability-full
python tools/bench/benchmark_scalability.py measure --output /tmp/scalability-full --samples 3
```

Verification never requests a clock, including its Wasm runner. Disable
`UNI_COMPILER_PROFILE` before verification; active profiling is rejected. Execution checks
exact stdout and zero exit/guest status. Each scenario preserves its source
snapshot, all output artifacts including native cache objects and receipts,
commands, stdout, stderr and execution results under `SIZE/verified/SCENARIO`.
The mutable build tree is `SIZE/work`. Failures leave incomplete manifests and
partial scenario evidence. Choose a new empty directory to retry; verification
refuses to overwrite any existing evidence.

Pins include tracked repository files, the harness, tool binaries and versions,
resolved executable paths, relevant compiler environment, generated sources,
runners and output artifacts. Pins are checked before/after verification and
measurement. Measurement first rejects modified source, tools, artifacts or
evidence and requires a clean committed compiler checkout. A commit or code
change after verification requires a fresh verification directory. Run only
while other benchmark/agent workers are idle; the script cannot determine
whether unrelated machine activity affects scheduling.

Measurement requires at least three rounds. Each round reconstructs the verified
baseline at the same working path, removes output caches for cold, and repeats
the entire four-scenario sequence. Sources and expected outputs must match the
verified sequence. Only the complete compiler **build subprocess** is timed;
generation, mutation, artifact copying, hashing and execution checks are outside
the timing interval. Reports contain individual `build_ns` values, with no
statistical or performance conclusions. These are warm operating-system-cache
build observations, not cold disk measurements or runtime benchmarks.

`report.json` and `measurements/ROUND/SIZE/SCENARIO` retain results and failures;
a second measurement attempt in that directory is refused. The original verified
snapshots remain intact. The working tree changes as measurement rebuilds it.
Do not treat an incomplete report as a successful experiment.

For cheap correctness smoke checks, select sizes explicitly and override shape:

```sh
python tools/bench/benchmark_scalability.py verify --sizes small --lines 120 --modules 3 \
  --output /tmp/scalability-smoke
python -m unittest tests.test_scalability_benchmark -v
```

The overrides apply to every selected size. Smoke results validate the harness,
not the default 10k/50k/100k scale. No measurements or scaling conclusions are
checked into this change.

Executable/Wasm hashes must match verification on every measurement build.
Immutable verification snapshots are rehashed after measurement; only the working
build directories may change. Sizes and engines use fixed order, with sequential
edit scenarios; this harness does not claim randomized sampling or collect peak RSS.
