# Allocation domains: implementation boundary

> **Superseded** by [docs/design/memory-design.md](memory-design.md) (2026-12-10), which is the design authority for allocators, memory bounds, profiles and the failure model.

Status: the bounded hosted flat-buffer slice is implemented and gated
(1,084/1,084 conformance checks); see [the API and limits](../reference/arenas.md). Full allocator-capability
and nested-library integration remain unimplemented. This document records the remaining
proof obligations after the Set and Wasmtime checkpoint (`72f6f57`). It supersedes
the scratch proposals wherever they claim header generations prevent stale
pointer reuse or use liveness alone to authorize arena reset.

The goal is explicit allocation domains whose storage cannot outlive its arena,
whose growth and destruction use the originating allocator, and whose reset
cannot invalidate a live owner or view. An explicit, hosted, flat-buffer arena
is the first slice; it is not completion of allocator capabilities for Map/List.

## Verified current constraints

- Buffer descriptors do not carry a domain. Destruction is selected by type;
  allocations and releases ultimately reach the backend allocator.
- Direct Wasm has a 16-byte allocation header with an unused word at offset 12.
  Clang Wasm's `{u64 size; pointer next; int free}` header is also 16 bytes, with
  no spare word. Native allocations currently use plain `malloc`/`free`.
- `crank_lang/semantics/liveness.py` inserts last-use drops after statements. Nested blocks process
  their own declaration candidates. Non-mut by-value owner parameters can remain
  allocated until after the first statement even when never used. Structured exits have separate
  cleanup; match/iteration bindings must be included in that cleanup model.
- Origin summaries currently describe slice returns, not general owner transfer
  or arena invalidation. The first prerequisite makes `effective_live` follow a
  terminating transitive closure of binding origins. Existing origins are
  generally flattened to storage roots; owner-to-arena metadata is still absent.
- Traps do not unwind. This proposal does not change that behavior or promise
  reuse of an instance after a trap.

## Runtime routing is not a lifetime proof

A proposed block-header tag identifies the allocator of a **live block**. A
generation can detect some mismatches with an untouched old header. It cannot
guarantee detection of a stale pointer after address reuse: the new allocation
rewrites the header, and the stale pointer reads the new tag. The same issue
exists after resetting and reusing a bump arena.

Static provenance must establish lifetime safety. Runtime tags, double-release
flags and arena live counts are defensive assertions, not a substitute. No
pointer or public Buffer descriptor change follows from this correction.

Growth must allocate in the original block's domain, stage the initialized
prefix, publish the descriptor only after success, then release the old slab.
On OOM, the old owner and the arena bump position must remain unchanged. Releases
of bump sub-blocks do not reclaim space until reset.

Before runtime implementation, freeze these choices in the operational contract:

- Clang Wasm header packing versus a larger domain-enabled header. Packing a
  free flag and tag into one word reduces the available tag/generation bits.
- Zero-capacity domain identity. A proposed header-only allocation preserves it
  without descriptor changes, but consumes arena budget and can fail.
- Whether `live_allocations()` counts only the arena's backing allocation or
  also its sub-blocks; how zero-capacity sub-blocks participate in arena counts.
- Arena size/alignment accounting, slot exhaustion and generation retirement.
  All bounds must be checked before arithmetic narrows or allocator state moves.

Domain-free programs should retain their current allocator path. Validate that
claim by compiling the same sources with the same options and comparing artifacts.

## Static analysis and cleanup obligations

Track local arena identities and symbolic parameter provenance separately from
ordinary binding identity. Owner provenance is conservatively unioned through
moves and supported return flows. Views retain their own backing roots; scalar
results such as lengths do not inherit an arena dependency.

Checking invalidation against `live_before` is insufficient. A value can be dead
to future source expressions but still await destruction. The invalidation check
must run **after last-use drops are inserted**, before emission, and replay the
actual cleanup obligations. It must include:

- owner parameters, local bindings, moved-from state and explicit drop nodes;
- scope-cleaned match/iteration bindings when those forms become admissible;
- branches, loops, return, break, continue, error propagation and deferred calls;
- earlier operands and temporaries still pending cleanup within the statement;
- live views and aliases, not only owning values.

An invalidation with outstanding dependencies produces a normal source diagnostic
(proposed E172), not an internal compiler error. The analysis may conservatively
reject uncertain control flow; it must not assume a destructor ran because the
source value has no further uses. A separate internal assertion can check the
analysis implementation, but cannot replace the user-facing check.

Implicit destruction of Arena is also invalidation: check its automatic drop and
structured-exit cleanup, including error propagation. Rooted owner bindings need
new origin metadata, not just transitive traversal of existing view metadata.
That metadata and root retention must feed drop insertion so an arena is not
dropped immediately after its last allocation call while children remain alive.
Exit cleanup must discharge dependent owners and view obligations before the
arena. The post-drop check verifies the resulting schedule.

Current ownership analysis does not preserve moved-from flow state for this new
pass. Either retain that information explicitly or conservatively retain the
source's obligation until its scheduled cleanup; the latter can reject valid
programs. Do not silently assume every scheduled drop still owns a value.

Current drop batches use reverse binding ID, and scope cleanup uses reverse owner
registration. Transitive retention alone does not establish a safe destruction
order for future owner dependencies. Before adding owner-to-arena edges, enforce
that each dependency precedes its dependent in the relevant scope, or implement
dependency-aware scheduling for both automatic drops and structured exits.
Views redirected to later-declared storage do not themselves have destructors;
their existing ordering cannot be generalized to owning dependencies.

When invalidating helpers are admitted in a later slice, call conflicts must use
both owner provenance and view backing provenance. Otherwise a helper called with
`arena` and `buffer.view()` can invalidate its other argument despite that slice
having no owner provenance. In the first slice, the corresponding check protects
a view created before local reset and used afterwards.

## First implementation slice

Use the following bounded scope for implementation and independent tests:

1. Local, immediately bound arena construction; explicit allocation and inspection
   operations. Reset is a standalone statement whose operand is the direct name
   of that arena local, not an alias, field, parameter or nested expression. No
   by-value parameter, copy, move or return of Arena.
2. Flat rooted Buffer locals with copyable element types, and their views. Reject
   owning element types even when their children use the default allocator.
   Reject rooted storage in records,
   enums, arrays, containers, contexts and deferred operations. Arena itself
   cannot be stored in those forms.
3. Helpers receiving `mut Arena` may allocate and return rooted buffers through
   checked return summaries. They may not reset, move or drop that parameter,
   through aliases, deferred calls or callees. Reject deferred operations carrying
   Arena or rooted values. With reset restricted to a directly created local and
   Arena transfer forbidden, these restrictions can be checked at each operation;
   general invalidation-effect summaries are deferred. Return summaries still
   require a fixed point for recursive calls.
4. Reject unknown or unsummarized rooted flows. Summaries must preserve provenance
   through by-value buffer identity helpers and generic specialization, or reject
   those calls explicitly; ordinary library calls cannot silently erase roots.
5. Apply the post-drop invalidation check, transitive view/root retention and
   local-arena escape rejection before enabling backend arena operations.
6. Hosted execution first. Freestanding remains rejected until a separately
   specified static-region allocator and resource proof are implemented.

Later slices add containment/store summaries, extraction result provenance,
invalidating helper effects, and allocator-capability syntax. Text, List and Map
integration requires those summaries; it is not covered by the flat first slice.

## Acceptance evidence

Static negatives must cover unused owner parameters, outer owners last used in a
nested block, pending arguments, views passed beside an invalidator, deferred
uses, recursive helpers, local-arena returns and generic/aggregate escape paths.
Include positive counterparts: allocation with existing children, reset after
actual cleanup, independent arenas, and scalar results escaping safely.

Runtime tests must cover live-block routing, zero-capacity identity, byte-budget
accounting, failure without bump/descriptor mutation, growth, reset, eventual
cleanup, memory growth and separate instances. Exhaustion thresholds need not
match across native and Wasm; compare each target's results and recovery against
its stated budget.

A checking interpreter should retain allocation identity and poison or avoid
reuse of released regions so stale accesses cannot be hidden by address reuse.
Native ASan does not automatically see boundaries between bump sub-allocations:
poisoning/redzones need dedicated tests before claiming sub-allocation coverage.
Do not assert that every stale pointer after reuse triggers a tag mismatch.

Each slice requires independent review, four-engine conformance and appropriate
sanitizer/bounded-memory checks before integration. The lifetime-closure
prerequisite below changes compiler analysis only. It adds no arena runtime,
new measurements or allocator completion claim.

## First prerequisite validation

`tests/test_lifetime_dependencies.py` exercises multi-hop metadata, diamonds,
cycles, self-roots, input immutability and origin sentinels. Missing non-negative
binding identities remain metadata errors. The source-pipeline checks cover view
chains, helper-returned views, deferred uses, nested-block drops and independent
owners. Those schedule checks also pass before the closure change because the
current origin analysis already flattens their roots; they are preservation
checks, not evidence that arenas or owner provenance have been implemented.
