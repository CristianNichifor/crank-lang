# Immutable analysis pilot

This slice tests the boundary between immutable function structure and
request-local analysis state. It is not a new incremental frontend or a
performance claim. The production compiler keeps its existing liveness path;
the pilot is private and opt-in for parity tests.

## Boundary

The first supported subset is straight-line scalar code. Existing binding
assignment runs first. The pilot then projects supported statements into an
immutable representation and computes backward liveness into a separate result
table. No mutable syntax nodes, tokens, attribute dictionaries or binding-info
tables belong to the immutable structure.

The compatibility adapter writes fresh liveness facts onto the current
request's owned nodes. Origins, arena provenance, drop insertion, cleanup
verification and IR verification still run normally. Unsupported functions use
the existing analysis. A test must prove that a supported function actually
took the pilot path rather than silently falling back.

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

Expand the representation only after parity is established. Binding assignment,
origins and drop insertion need explicit analysis interfaces before their mutable
graphs can be removed. Cached structure also needs complete semantic dependency
validation before it can replace rechecking. A liveness sidecar alone does not
make replayed checked facts fresh.

Direct Wasm address lowering is tested separately. Omitting multiplication for
a physical one-byte stride is an instruction reduction, not evidence of faster
guest execution. Bounds checks and evaluation order remain unchanged.
