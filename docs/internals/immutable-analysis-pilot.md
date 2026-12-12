# Immutable analysis pilot

This slice tests the boundary between immutable function structure and
request-local analysis state. It is not a new incremental frontend or a
performance claim. The production compiler keeps its existing liveness path;
the pilot is private and opt-in for parity tests.

## Boundary

The supported subset is stamped, nongeneric straight-line `i32` functions. The
pilot projects their immutable body shape before binding. One existing binder
visits the normal function order, writing scalar binding IDs to request-local
slots while binding unsupported functions as usual. The binder still constructs
the complete binding table with tokens and types from the current request.
Backward liveness reads the same shape and current slot IDs and writes its own
result table. No mutable syntax nodes, tokens, attribute dictionaries or
binding-info tables belong to the shared shape.

The compatibility adapter writes bindings and fresh liveness lists onto the
current request's owned nodes. Origins, arena provenance, drop insertion,
cleanup verification and IR verification still run normally. Aliased executable
structures are declined, including a projected function sharing mutable
structure with a legacy one. A test proves that two fresh requests can use the
same shape object before binding, with separate facts rather than a cache hit.

## Acceptance

- Default and pilot lowering agree on full checked IR, binding identities,
  diagnostic spans and the complete generated C bundle.
- Two analyses of shared structure use independent binding contexts and result
  tables. Mutating a projected legacy result cannot affect either the structure
  or another request.
- Unsupported control flow, ownership and unfamiliar metadata fall back without
  changing existing behavior.
- Snapshot capture, thawing and validation remain in place. The pilot still
  allocates projection and compatibility data; it does not demonstrate reduced
  copying, memory usage or compile time.

## Next boundaries

Expand the representation only after parity is established. Origins, arena
provenance and drop insertion still need explicit analysis interfaces before
their mutable graphs can be removed. Cached structure also needs complete
semantic dependency validation before it can replace rechecking. Sidecars alone
do not make replayed checked facts fresh.

Direct Wasm address lowering is tested separately. Omitting multiplication for
a physical one-byte stride is an instruction reduction, not evidence of faster
guest execution. Bounds checks and evaluation order remain unchanged.
