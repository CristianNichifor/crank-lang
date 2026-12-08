# Incremental scalar-call reuse

This experimental slice builds on b28fff4 (PR #21). It addresses the real
arithmetic generator: every score_i function calls generic identity(i32, value),
so the earlier no-call scalar cache could not reuse those large bodies.

## Supported work

FunctionReuseSession caches scalar leaves and non-generic scalar callers whose
calls are all to generic targets with call-free source bodies and replayable
scalar/integer substitutions. Concrete generic callee bodies remain freshly
lowered and checked. Ordinary calls, builtins, recursive generic calls, owners,
borrowed signatures and ambient contexts conservatively miss.

Specialization recipes retain the first request for each concrete target in
order. Current source identities, revisions and substitutions are validated
before requests are replayed through the current Lowerer. Generated callee names
are remapped simultaneously. A remap refreshes the cached pre-analysis body and
recipes together and forces a new final snapshot for that request; the next
unchanged request can reuse it.

Only eligible functions receive final immutable snapshots. A private capture
entry relies on completed Lowerer IR verification; public snapshot APIs still
verify. No mutable result is lazily frozen after being returned to a caller.
Only the latest successful program is retained, and failures do not publish.

Authorized hits skip initial body lowering, concrete body checking and
ownership. Current declarations/signatures, source checking, bindings/liveness,
origins, arena/drop checks, effects and final IR verification remain fresh.
Private hooks accept the producer's transaction type; this is an API contract,
not an isolation boundary against arbitrary Python code modifying the compiler.

## Correctness evidence

The tests use a small instance of the unchanged benchmark_scalability generator,
with no easier probe functions. They compare full stable-ID IR and emitted C /
Direct Wasm against fresh compilation, including ordinary fresh output. They
cover generic body/signature/constraint edits, import invalidation, new
specializations that renumber callees, third-request snapshot identity,
failed-request recovery and mutable-result isolation. Global analysis hooks
are observed on hits.

An untimed two-module worker regression pins these counts:

| Request | Bodies reused / skipped | Final snapshots built |
| --- | ---: | ---: |
| Cold | 0 | 2 |
| Unchanged | 2 | 0 |
| One leaf-body edit | 1 | 1 |

These counters establish omitted work, not a latency or memory improvement.

## Bounded performance comparison

The separate quick-function-reuse mode compares this producer against fresh
stable-ID compilation. It preserves historical SemanticSession evidence and
requires useful body/ownership skips and fewer checks before admitting timing.
The fixed workload is approximately 50k lines with cold/unchanged/leaf-edit
scenarios and three paired rounds. A shared 300-second deadline includes
preflight; complete IR fingerprinting is preflight-only. Timeout leaves
incomplete evidence without a performance summary.

No benchmark was run for this implementation. It does not cache emitted code,
persist snapshots to disk or skip general source checking. General call graphs,
owning/borrowed functions and broader semantic-pass caching remain future work.
