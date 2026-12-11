# Native configuration diagnostics

This experiment investigates the configuration benchmark without editing the
compiler, parser library or language ports. It generates isolated native C
copies for both Unified and the handwritten C reference:

- `baseline`: original generated/reference source, native release flags.
- `no_duplicates`: uninstrumented copy with only duplicate search removed.
  **Not semantically equivalent:** duplicate keys are accepted. Used only as a
  removal experiment on the known-unique workload, never a benchmark replacement.
- `counters`: allocation requests, actual allocation calls, explicit requested
  copy bytes and duplicate-search counters. No phase clocks.
- `phases`: coarse input, UTF-8, duplicate-search, field construction and table
  growth clocks. No per-iteration counters.

From the repository root:

```sh
python3 profile_config.py verify --output-dir outputs/config-profile
python3 profile_config.py measure --output-dir outputs/config-profile --samples 9
```

Each run verifies 220 inputs on each full-semantic variant (three variants, two
backends), the three unique workloads and an intentional altered-semantics
witness on each scan-disabled variant: 1,328 comparisons. Six additional
counter captures check exact visits and key comparisons. The independent tests
exercise zero-length fields, short-circuiting, duplicates and input-growth
boundaries:

```sh
python3 -m unittest tests.test_config_profile
```

Measurement uses nine seeded randomized paired rounds on the same large input
as the frozen benchmark: 2,048 entries, 194,973 bytes. It records process wall
for baseline and duplicate-disabled binaries separately from instrumented phase
intervals. There are 54 samples. Preparation, validation, source/artifact hashing
and counter captures are outside those intervals. Original/generated sources,
IR and binaries are fingerprinted and rechecked afterward.

`perf` is not installed; no sampling profile, package installation or kernel
configuration change is included. This is diagnostic instrumentation and an
ablation experiment, not statistical proof of the previous benchmark's cause.
Removing the scan can change optimizer output/code layout. Phase clocks also
have overhead: Unified fields have three timed calls; C uses one timed block.
Scopes are inclusive of callees and omit unrelated work, so their sum is not
unmodified program time. Generator notes state the exact boundaries.

Unified allocation requests can include rejected zero/oversized requests;
`malloc_calls` counts calls after that guard. C records malloc and realloc
separately; Unified native input growth calls realloc and counts it as an
allocation request and malloc call. Explicit copy-request bytes exclude
compiler-generated moves and libc-internal realloc copies; zero explicit input
copy in either program does not mean zero actual bytes moved. Zero-copy ByteBuf finish should not be inferred to allocate
again simply because its result is a Buffer.

Both Wasm backends use custom allocation here. Clang Wasm's implementation in
`c_runtime.h` scans all allocation headers, whereas direct allocation tracks a
free list. The native experiment does not quantify those Wasm paths or establish
why direct Wasm was faster in the archived benchmark.

The completed [findings](FINDINGS.md) link the exact raw archive and all measured ranges.
