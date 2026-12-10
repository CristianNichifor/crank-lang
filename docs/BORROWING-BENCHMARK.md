# Borrowed access and explicit copying

`benchmark_borrowing.py` checks and compares the same scalar workload through
native C/Clang, Direct Wasm and Clang Wasm. Its source is
`benchmarks/borrowing/main.uni`; the independent byte-level digest oracle is in
`tests/test_borrowing_workload.py`. There are no benchmark measurements merely
because this harness or its tests exist.

Each invocation populates an Arena-backed Map and List once with 64 Parcel
values containing validated Text. The read kernel performs three read-only map
lookups per iteration, retains overlapping `!ref` results, inspects Text with
`as_bytes`, and traverses `List.as_slice` every sixteenth iteration. The default
10,000 iterations therefore perform 30,000 lookups plus 40,000 traversed Parcels.
Each call creates and cleans up its own populated state; warm calls do not retain
the previous call's owners.

Three exported functions are reported separately:

| Function | Work |
| --- | --- |
| `benchmark` | Construction, borrowed reads, checks and cleanup. |
| `control` | The same populated state, boundary markers, invariant checks and cleanup; skips the read kernel and returns setup digest 8447. |
| `clone_benchmark` | The same lookups, traversal and fold order, with a fresh default-heap byte Buffer copied before each Text-byte inspection. |

The clone variant adds allocation/copy work deliberately. At 10,000 iterations
its source predicts 70,000 Buffer allocations and 520,000 explicitly copied
payload bytes. These are source-derived counts, not dynamic allocation counters
or a count of every compiler/runtime copy. The result digest is identical to
borrowed inspection. There is no exclusive-mut comparison: an alternative that
copies owning values or changes the operation sequence would not isolate access
mode. Lexical borrow checks are not runtime locks, and this experiment does not
estimate locking overhead.

## Verification

```sh
python3 benchmark_borrowing.py verify --output-dir outputs/borrowing-run
```

Use a fresh ignored or external output directory. Verification copies and pins
the current source snapshot, builds all three artifacts and the small native
scalar runner, and checks each function at 0, 1, 12, 17, 65 and the requested
iteration count. It also checks repeated calls after three warmups. Every scalar
digest, complete `BORROW_BEGIN`/`BORROW_END` output pair, process status and
observed Wasm input consumption is validated. An operational failure returns a
failure sentinel or incomplete markers and rejects the run; it is not recorded
as a fast sample. Native input consumption is not observed; zero input is
supplied and the workload uses none.

Verification uses genuine no-clock runner paths: no native `clock_gettime`,
Wasm `performance.now`, or Python performance timer is called. Source assertions
check zero final live owners and unchanged live allocations/Arena remaining
around reads, with both populated collections retained through the checks.

Unchanged live count alone cannot exclude balanced allocation/free. Preparation
therefore checks the entire transitive lowered-IR `read_phase` call graph. Every
reachable ordinary function must have a checked, empty allocation/construction
effect. Only `view`, `fail` and the pure integer intrinsics `load_u32_le`,
`load_u64_le`, `wrapping_add` and `wrapping_mul` (used by key hashing) are
admitted, and `view` and `fail` must both appear; unknown calls, effect schemas or unchecked summaries fail closed. Traversal includes all
Node children and structured attributes, including branches and arms. This is a
static nonallocation proof plus independent runtime live/bump invariants, not a
dynamic request counter. The clone kernel is intentionally outside that proof.
The harness and workload oracle share only exact effect-summary acceptance;
their graph/intrinsic checks remain separate. The validator requires literal
`checked: True`, empty lists and exactly the known fields, rejecting foreign or
future effect fields even when false. It validates the supplied summary; it does
not establish completeness of cleanup effects or enable custom providers.

## Measurement and limits

After committing, verify a fresh output directory from the clean snapshot, then
the owner can measure in a quiet project window:

```sh
python3 benchmark_borrowing.py measure --output-dir outputs/borrowing-run --samples 5
```

Measurement requires matching committed source/tool/artifact pins. Five seeded
paired rounds are the default, with at least three required. Each engine/call
group keeps the three functions adjacent with shuffled order. The report keeps
observed min/max ranges and same-round extra-copy-minus-borrowed differences and
time ratios. Control times are raw: subtracting independent medians is not a
pure-read measurement and is not performed.

Measurement records read-only host snapshots immediately before the timing
rounds and after the final sample, before separate RSS collection. These include
CPU model, logical CPU count, allowed affinity set, 1/5/15-minute load averages,
and readable Linux frequency policies and turbo controls. Missing or denied
fields retain an unavailable reason. Sysfs values remain raw strings; frequency
values are kHz, and turbo controls retain their original names and polarity
(`no_turbo` versus `boost`). No settings are changed. These boundary observations
do not prove constant frequency, isolated CPUs or an idle host during samples;
the affinity set does not establish CPU pinning. Verification collects no host
snapshots or timing observations.

Native timing uses an in-process C `CLOCK_MONOTONIC` interval around one exported
scalar call. Loading the shared library, result validation, stdout flushing and
host record output are outside that interval. Guest marker writes/formatting
inside the function remain included. Wasm guest timing surrounds the complete
export call, including marker callbacks. First/fourth labels mean zero/three
checked warmups in a fresh process and, for Wasm, a fresh instance. Wasm module
compile/instantiate time and whole-process time remain separate raw fields.
These are combined construction/read/check/cleanup measurements, not isolated
read-phase timings. Host/marker overhead is not claimed equivalent across engines.

Linux child peak RSS is mandatory: one checked, untimed first call for every
engine/function runs separately through the existing `benchmark_rss` collector.
The collector source/binary are preserved and rehashed. RSS covers the whole
native dlopen runner or Node process; it is not live collection heap. Both Wasm
artifacts record decoded initial/maximum memory limits, including undeclared
growable maxima.

`verification.json` and `raw.json` retain complete source/snapshot pins, compiler,
native/Wasm linker and host identities, exact commands, artifacts, allocation
effect proof, oracle cases, all warmups/calls, output hashes, RSS and paired
statistics. Source, dirty-state, snapshot, tool or artifact drift rejects a run.
Missing RSS or malformed/partial calls reject the report. Observed ranges are
not confidence intervals; no universal speedup, cross-engine host equivalence
or compiler optimization benefit follows from adding extra copy work.

## Hosted Direct Wasm compiler comparison

Select `borrowing` in the manual **emitted C benchmark** workflow to compare
`60b06b1fd613dee36a5eab7985d61bd339d19d01` (#35's parent) and
`c30f465668142d3d39697b649cc43aad56ad02d0` (#35). The harness commit is recorded
separately from these exact compiler commits. Both snapshots build on one x64
runner with Python 3.14.0 and Node 24.11.1. The source workload, core library,
oracle and Wasm runner must match. Both Direct artifacts pass the complete
no-clock borrowing preflight, including the clone and control cases and both
read-kernel allocation audits, before any measurement.

The focused run times only `benchmark` and `control` at 10,000 iterations.
Baseline and candidate run adjacently for each function and first/fourth call,
in one seeded three-round schedule with the middle round reversing pair order.
Guest, compile, instantiate and process times are reported separately.
Construction control is never subtracted. This run does not measure RSS,
native, or Clang Wasm and is not comparable as a pair with previous host runs.
The workflow caps the timing step at five minutes and the job at ten minutes.
The evidence artifact includes the two Direct Wasm builds, complete verification
receipt, available raw samples and the paired report when the run completes.

## Measured checkpoint

The user-cleared five-round run at `b2743e5` is archived in
[results/b2743e5](../benchmarks/borrowing/results/b2743e5/NOTES.md).
Borrowing was faster in every fourth-call pair on all three engines; first-call
Clang Wasm favored copying. The archive retains that reversal, all observed
ranges, separate RSS observations and independently recomputed paired statistics.
It establishes neither a universal runtime improvement nor lower process RSS.
