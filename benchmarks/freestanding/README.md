# Freestanding checksum benchmark

The kernel generates 24-bit samples from a 32-bit seed and folds them into a
32-bit checksum. Counts above 1,048,576 are clamped. A count of zero returns the
seed. The Unified module includes a pure `main` for the conformance suite.

Run the oracle and artifact checks without recording timings:

```sh
python tools/bench/benchmark_freestanding.py verify
```

In the measurement window, run against a new output directory:

```sh
python tools/bench/benchmark_freestanding.py measure --output-dir outputs/freestanding-local
```

The harness builds the same Unified source for direct freestanding Wasm,
Clang freestanding Wasm and hosted native release. A separate hosted Clang
release build uses the matching handwritten C kernel. Clang builds use `-O2`;
the direct emitter uses its production settings. Python, Node and Clang must
be on `PATH`.

Verification compares every artifact to the Python oracle across zero counts,
seed bit boundaries, random cases and counts at and above the cap. The Wasm
runner checks that the binary has no imports. The harness also checks the
profile sidecar against the Wasm hash and requires zero `memory.grow`
instructions and no allocator.

Each measurement round randomizes build and execution order independently.
The variants receive the same seed and count within each paired round. Each
execution uses a fresh process. The first call precedes checked warmups and a
timed batch. Every timed call goes through the Wasm export or an external
shared-library symbol via ctypes, then the harness checks every result.
Neither build time nor Node compilation is included in guest timings.
The warm batch includes result capture and the host call boundary. V8 may
continue tiering during the batch. Increase `--calls` if a batch fails the
timer-resolution check.

The output directory contains the verified artifacts, `raw.json` with
individual samples and build metadata, and `report.md` with medians.
