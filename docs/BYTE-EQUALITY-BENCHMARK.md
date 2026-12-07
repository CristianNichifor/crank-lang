# Direct Wasm byte equality pointer caching

`benchmark_byte_equality.py` compares two builds of the same compiler snapshot
and unchanged `benchmarks/borrowing/main.uni`. The baseline patches only
`cache_byte_equality_pointers` to return false. The candidate uses the exact
`[]u8`/`[]u8` specialization. Eager aggregate operand capture and all other
compiler behavior remain enabled in both variants. This experiment includes no
local-slice caching optimization.

The workload calls read-only Map lookups on four-byte keys, inspects borrowed
Parcel/Text data and traverses a borrowed List slice. It retains the full
existing export call: construction, reads, digest, allocator/Arena invariants,
cleanup and `BORROW_BEGIN`/`BORROW_END` markers. `control`, `benchmark` and
`clone_benchmark` are reported separately; control is never subtracted. See
[BORROWING-BENCHMARK.md](BORROWING-BENCHMARK.md) for the workload and oracle.

Preparation rejects a no-op comparison. It requires the complete changed
function-body set to equal the exact byte-slice equality helper set, two added
i32 pointer locals, and unchanged other helper diagnostics. It hashes all
encoded non-body module sections and every function body separately, and
requires identical ABI, typed IR, memory limits and read-kernel allocation
proof. Static counts are decoded opcode counts, not dynamic load counts or
causal timing evidence. The correctness suite independently checks guarded
pointer loads, payload short-circuiting, evaluation order and other equality
specializations; the benchmark does not substitute for that suite.

All verification evidence and measurements must live under persistent ignored
`outputs/`. Source snapshots include every tracked and nonignored untracked
file, with SHA-256 hashes, actual HEAD and dirty state; no allowlist signature
can approve a different compiler source. Source, copied snapshot, artifact,
Node/Clang/Python executable and Wasmtime distribution pins are checked again
before and after measurement. Paths alone do not identify runtime versions.

```sh
python3 benchmark_byte_equality.py verify \
  --output-dir outputs/byte-equality-verify \
  --wasmtime-python /absolute/path/to/wasmtime-environment/bin/python
```

Choose a fresh nonexistent directory. Verification builds both variants from
one copied snapshot, validates all three exports at 0, 1, 12, 17, 65 and 10,000
iterations, and validates repeated calls. Node and Wasmtime both run untimed.
The Node runner is the unchanged `borrowing_wasm_runner.mjs`; its no-clock path
and Python's no-clock verification path do not collect performance samples.
Every digest, complete output marker pair, return status and consumed input
count must match. Guest invariants enforce unchanged live owners and Arena
remaining across borrowed reads, and zero final live owners. The closed
transitive IR allocation proof complements these runtime checks: live counts
alone cannot exclude balanced allocation/free.

Actual timing needs a clean committed source freeze, a fresh verification from
that freeze, and fresh owner clearance for a quiet project window. Do not treat
an earlier permission to build or verify as permission to time.

```sh
python3 benchmark_byte_equality.py measure \
  --output-dir outputs/byte-equality-verify \
  --quiet-window 'owner clearance and current UTC date/time, verbatim'
```

Measurement uses nine seeded rounds. Each first/fourth-call and function group
has adjacent baseline/candidate processes, alternates which variant starts,
and shuffles group order deterministically. Each sample has a fresh process
and instance: first calls use no warmups; fourth calls follow three checked
untimed warmups. The complete raw execution order, commands, output hashes,
compile/instantiate time, full export-call time and process time are retained.
The report contains observed median/min/max values and same-round paired
deltas/ratios. Ranges are observations, not confidence intervals.

Separate mandatory untimed first-call RSS runs follow timing for all six
variant/function combinations, using the checked Linux wait4 collector.
Whole-process peak RSS includes Node and is not the guest's live heap.
Module sizes, initial/maximum memory pages and read-only host snapshots are
also retained. RSS is neither sampled in the timing runner nor optional.
Wasmtime remains untimed. No results exist merely because this harness or its
tests exist; synthetic protocol tests generate no performance evidence.
