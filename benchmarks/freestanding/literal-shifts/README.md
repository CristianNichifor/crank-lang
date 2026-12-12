# Literal-shift compiler comparison

The four variants are baseline and candidate Direct Wasm, plus baseline and
candidate Clang Wasm controls. The harness extracts Git archives of baseline
`78d6b11` and the explicit candidate commit. Each snapshot builds its
freestanding checksum example through its own CLI. The example's SHA-256 must
match the prior run. Clang uses `--release` and the direct emitter uses its
production settings.

Validate a frozen candidate without collecting timings:

```sh
python tools/bench/benchmark_literal_shifts.py verify --candidate CANDIDATE_COMMIT \
  --output-dir outputs/literal-shifts-verify
```

The verifier checks 88 independent oracle vectors on each variant, matching
freestanding profile evidence and an import-free Node instantiation. The
baseline Direct Wasm full hash and size must match the [prior
archive](../results/ad7a5b1/raw.json). For both Clang controls, the standard Wasm
sections must match the prior build. This fingerprint hashes the Wasm header and
all non-custom sections in original order with canonical section lengths. Its
expected digest was derived from the prior Clang artifact after matching that
artifact's full SHA-256 to the archived metadata.

In the approved project quiet window after the full gate:

```sh
python tools/bench/benchmark_literal_shifts.py measure --candidate CANDIDATE_COMMIT \
  --output-dir outputs/literal-shifts-local
```

Nine rounds pair all four variants with the same seed and 1,048,576 samples
per call. Build and execution order are randomized independently within each
round. Each execution uses a fresh Node process with the host's caches left
warm. First call, four warmups and 32 timed warm calls are checked against the
oracle. Build, Node compilation, instantiation, first call and warm batch have
separate timers. The report includes medians, ranges and paired first-call and
warm ratios. These timings do not identify which tier or OSR path V8 used.

The output contains the verified artifacts, individual samples and provenance
in `raw.json`, and `report.md`. Full as-built hashes remain available for
inspection, including Clang custom sections whose debug paths can vary across
builds. Only Wasm variants are timed.
