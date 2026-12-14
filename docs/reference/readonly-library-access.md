# Read-only library access

This work extends reusable read-only access without storing views in owning
records or adding lifetime annotations. Implementation and validation status are
recorded separately; a design statement is not a completed feature.

## Implemented first slice: slices returned from read-only parameters

A helper may return a read-only slice into storage borrowed through a `ref T`
parameter. For example, `as_bytes(text: ref Text) -> []u8` borrows the Text's bytes;
it does not transfer Text, allocate, or expose mutable bytes. A by-value owner
parameter is not an eligible origin: its storage is destroyed on function exit.
Mutable parameters and local storage retain their existing return restrictions.

Inferred return-origin summaries identify every parameter that may back the
result. At a call, the result retains the corresponding caller storage roots,
including allocation-domain dependencies. Helpers may forward these views.
Multiple read-only views may coexist. A live view prevents mutation, relocation,
move, reset or destruction that would invalidate its backing. A reference to a
materialized temporary cannot become an escaping result. Existing last-use and
scope/defer rules govern retention; this slice introduces no owner destructor
for a view and no new ABI representation.

Views remain excluded from long-lived record fields, owning containers and
error-union payloads. Returning mutable access is outside this slice.

## Subsequent slice: owning elements and lookup results

Ordinary read-only traversal of owning Buffer elements already uses scoped
borrowed aliases. Reusable collection views and generic borrowed lookup results
must preserve this property: an element is neither copied nor registered as a
new owner. A lookup needs an explicit representation of absence and a retained
root for the original collection. A present empty Text must remain distinguishable
from a missing key.

The result must permit shared inspection and prevent conflicting mutation of
the collection, including insert, replace, removal, rehash and reset of a backing
arena. Field projections and helper calls must retain the original roots.
Existing value-returning lookup APIs must retain their current semantics.

Generic borrowed lookup results are now implemented as `ref T` / `E!ref T`;
see [docs/reference/borrowed-lookup.md](borrowed-lookup.md). They must not be implemented by copying an owning value and suppressing
its destructor, by leaking a private map entry, or by changing map storage merely
to imitate a contiguous slice of strided value fields.

## Validation requirements

Positive checks cover shared views, forwarding helpers, multiple possible
parameter origins, private-field access inside its defining module, heap/hosted/
fixed-region backing, zero allocation, cleanup and four-engine output parity.
Negative checks cover local and temporary escape, consuming parameters, mutation
through any alias, conflicting later call operands, move, growth, domain reset,
defer lifetime and storing a borrowed result. Compiler diagnostics must be normal
source diagnostics rather than internal errors.

## Selected lookup design and traversal prerequisites

The implemented lookup API is `get_ref(...) -> E!ref V`, using the existing
`key not found` error rather than introducing optional syntax. `return ref place`
explicitly borrows the value. Its nonowning representation, error-success origin
tracking and ephemeral-storage restrictions were implemented and gated together. See [docs/design/borrowed-results-design.md](../design/borrowed-results-design.md).

Reusable slices of owning elements are another separate semantic slice. Every
ownership/destruction classifier must treat the slice descriptor as nonowning,
while indexed owning values remain borrowed projections. Traversal must bind
aliases to existing slots, never snapshot owning elements. Descriptor copying,
ranging, helper returns and inner field views must retain the containing root
and all backing domains. Writable slices of owning elements remain excluded;
existing explicitly mutable Buffer iteration is a different operation. These
requirements are not satisfied merely by removing the admission check. The
implementation and its validation status are recorded in [docs/reference/owning-slices.md](owning-slices.md).

## Validation checkpoint

The first slice passed the full integration gate: 1,141/1,141 conformance cases,
compiler unit tests, 117 native sanitizer fixtures and 606 Direct/Clang entry
comparisons across 152 supported fixtures, zero unsupported. All 15 frozen files
matched after the run. Sixteen focused tests include repeated four-engine calls
with zero live owners, private fields, temporary/adaptation rejection, deferred
uses and hosted/fixed-region lifetime checks. The new example is pinned in the
required Direct corpus. This is correctness evidence, not a performance result.

## Concurrency boundary

These shared references describe borrowing in the current execution model, not
permission to transfer or share values between threads. Future transfer and
sharing rules must separately cover recursive fields, allocation-provider
affinity, capabilities and synchronization. Arenas and fixed regions should
remain thread-affine until an explicit alternative contract exists. Runtime
allocator registries, counters and host interfaces also need threading contracts;
sequential mutable exclusivity alone does not establish data-race freedom.
