# Hosted arenas

Hosted flat-buffer implementation verified across interpreter, native C, Clang
Wasm and Direct Wasm. Gate: 1,084/1,084 checks, 108 sanitizer fixtures and
564 differential entry comparisons across 143 supported fixtures.

This first allocation-domain slice supports flat buffers of copyable elements.
It does not yet support arena-backed Text, List, Map or nested owners, and it
adds no implicit allocator selection or capability-bundle syntax.

## Operations

- `arena(bytes: usize) -> !Arena` creates a positive-size hosted arena. Bind it
  immediately through `try` to a local. Zero gives `invalid arena size`;
  allocation failure, requests above 64 MiB or exhausted arena slots give
  `allocation failed`.
- `arena_reserve(mut arena, T, capacity: usize) -> !Buffer(T)` reserves storage
  for a copyable element type. The initialized prefix starts empty. Existing
  buffer push/pop/replace/swap-remove operations apply. Growth allocates within
  the buffer's original arena, even when another arena is in scope.
- `arena_remaining(mut arena) -> usize` reports unused bump-budget bytes.
- `arena_reset(mut arena)` resets the bump position only after all dependent
  owners have actually been cleaned up and no dependent view remains live.
  It is a standalone statement on the directly constructed local name.

Arena is opaque and owning. It cannot be copied, moved, returned, passed by
value, stored in an aggregate, or captured by a deferred operation. A helper
may borrow `mut Arena` to allocate and return a rooted buffer; it cannot reset
that parameter. Ordinary helper arguments carrying rooted buffers or views are rejected in this
first slice; direct `mut Arena` allocation helpers are the supported exception.
Intrinsic buffer reads, mutation and cloning remain available. Rooted
aggregate/container storage and deferred uses are rejected.

## Budget and ownership

A successful carve charges a 16-byte header plus payload size rounded up to
16 bytes. A zero-capacity reserve still charges 16 bytes and owns one live
sub-block; its non-null allocation preserves its domain for later growth.
Unused trailing budget smaller than a carve remains visible in `remaining`.

`live_allocations()` counts the arena backing allocation and every live carved
sub-block, including zero-capacity ones. Releasing a buffer decrements the live
count but does not restore bump space. Reset restores the budget. Destruction
releases the backing allocation after its children have been released.

Failed allocations and growth preserve the old initialized prefix, descriptor
and bump position. Growing a buffer stages the new slab in its original domain,
then releases the old slab only after success. Both slabs therefore consume
bump space until reset. `clone` produces independent default-domain storage.

There are eight live arena slots per instance. Tokens use four slot bits and
27 generation bits; a slot retires rather than wrapping its generation.
Tokens and block headers route live allocations. They cannot establish temporal
validity after an address has been reused. Static provenance is the safety proof.

## Cleanup and limits

Owner-to-arena dependencies retain the arena through actual child cleanup.
A post-drop check verifies reset and implicit destruction against the emitted
cleanup schedule, including structured exits. It may conservatively reject moves
whose obligations are not yet discharged. Ordinary language errors unwind;
traps bypass cleanup and provide no reclamation guarantee.

The first slice is hosted only. Native ASan checks the arena backing allocation,
but without sub-allocation poisoning it cannot detect every cross-carve overwrite.
Bounds checks and the provenance checker remain required. Fixed Wasm memory
budgets can produce different OOM thresholds from native or interpreter runs.
Domain-free programs retain the original allocator path; artifact comparisons
must state the exact fixtures and options checked.
