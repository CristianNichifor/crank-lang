# Direct Wasm immutable local slice experiment

`benchmark_local_slices.py` compares the same compiler snapshot with only the new
immutable local descriptor selector disabled (`baseline`) or enabled
(`candidate`). Existing slice-parameter caching remains enabled in both. The
source workload, core libraries, oracle, compiler tools and original borrowing
runner are identical. This isolates the local-only compiler change rather than
comparing moving revisions. No performance result follows from this harness.

## Verify without clocks

Use a fresh nonexistent ignored or external directory and the existing pinned
Wasmtime Python environment; the harness installs nothing:

```sh
python3 benchmark_local_slices.py verify --output-dir outputs/local-slices-run \
  --wasmtime-python /absolute/path/to/portability-tools/bin/python
```

The harness copies one source snapshot, hashes it and builds two Direct modules.
Baseline patches only `local_slice_bindings` to return an empty set. Verification
requires the `parcels` bindings in both read-phase functions to be selected,
initialized and consumed by readonly owning-element traversal in the candidate.
It also requires changed emitted target functions and module bytes, matching
typed IR, exports and declared memory limits, and equal closed transitive
read-kernel zero-allocation proofs. A no-op candidate fails verification.

Both exact artifacts run under Node and Wasmtime. Every function checks the
independent digest at 0, 1, 12, 17, 65 and the requested iterations (default
10,000), complete markers, status and zero consumed input. Node checks three
warmups before a fourth call; Wasmtime also checks mixed repeated functions on
one instance. Existing guest assertions retain unchanged live allocations/Arena
remaining around reads and final live0 after cleanup. Only the borrowed kernel
has the static zero-allocation proof; the clone control intentionally allocates.
Verification collects no performance clock, host timing snapshot or RSS sample.

Per-function diagnostic receipts preserve selected/initialized/consumed bindings,
emitted body hashes/bytes, frame size, locals and decoded static instruction
counts. Decoder immediates are skipped rather than mistaken for opcodes. Total
static load count need not decrease when loads move from traversal to binding.
These are static diagnostics, not dynamic instruction counts or a causal
performance estimate. No new guest or host callback timing instrumentation is
used. Parameter and non-Direct correctness remain covered by separate tests.

## Measure only after a clean freeze and fresh owner clearance

After the candidate is committed, rerun verification from the clean frozen source
in a fresh directory. Obtain a fresh quiet-machine window from the owner, then
record that clearance explicitly:

```sh
python3 benchmark_local_slices.py measure --output-dir outputs/local-slices-run \
  --quiet-window 'owner approved this run at YYYY-MM-DD HH:MM UTC'
```

The note records the operator's fresh clearance; it does not grant permission or
establish that the machine is idle. Earlier approval of implementation is not
clearance to run measurements. Dirty verification snapshots, changed sources,
snapshots, tools, Wasmtime package files or artifacts reject measurement.

Nine seeded paired rounds keep baseline/candidate calls adjacent for each
function and first/fourth group. Order alternates with a seeded starting side
(four/five orders per group), and group order is shuffled. Each call group uses
a fresh process/instance; first has zero warmups and fourth has three individually
checked warmups. Every invocation constructs and destroys its own collections.
The original Node runner retains `--no-wasm-lazy-compilation` and times the full
export, including construction, reads/copies, checks, cleanup and marker callbacks.
Compile/instantiate and Python whole-process times stay separate raw fields.
Wasmtime supplies untimed validation only.

Raw per-round pairs retain candidate-minus-baseline milliseconds and
candidate/baseline ratios, with min/median/max summaries separated by function
and first/fourth mode. Missing or duplicate pairs reject the report; a zero
baseline makes its ratio undefined. Construction control is raw and never
subtracted. Clone adds explicit allocation/copy work and is not a second compiler
baseline. Observed ranges are not confidence intervals. First/fourth reversals
or noisy/inconclusive results must remain visible.

Linux peak RSS is mandatory and collected after timing in separate checked,
untimed first-call processes for both variants and all three functions. Collector
source/binary and compiler receipts are preserved/rehashed. RSS covers the whole
Node process, not live collection heap, and one observation is descriptive.
Wasm initial/maximum memory limits are reported separately. Read-only host
conditions are sampled before/after timing; no CPU/frequency settings change.

`verification.json`, `raw.json`, variant `diagnostics.json` and `report.md` retain
source state, snapshot hashes, tools, Wasmtime distribution hashes, exact
commands, artifact inventories, validation cases, raw timing pairs, host
conditions and RSS evidence. Static improvements alone do not establish an
end-to-end win; choose the target metric and materiality criterion before
measurement, and retain correctness gates on both x64 and ARM64. This experiment
makes no universal optimization, memory-use or cross-runtime speed claim.
