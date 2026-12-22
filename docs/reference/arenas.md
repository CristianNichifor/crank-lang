# Hosted arenas

> **Design decisions superseded** by [docs/design/memory-design.md](../design/memory-design.md) (2026-12-10), the design authority for allocators, memory bounds, profiles and the failure model. This file remains the reference for implemented behaviour.

The committed flat-buffer checkpoint was verified across interpreter, native C,
Clang Wasm and Direct Wasm: 1,084/1,084 checks, 108 sanitizer fixtures and 564
differential entry comparisons across 143 supported fixtures.

The current working implementation also supports finite nested owning elements
and explicit arena-backed Text, List, Map, Set and ByteBuilder. The combined
integration gate passed 1,108/1,108 checks, 112 sanitizer fixtures and 580
differential entry comparisons across 147 supported fixtures, with none
unsupported. See [arena collections](arena-collections.md).
It adds no implicit allocator selection or capability-bundle syntax.

## Operations

- `arena(mut heap, bytes: usize) -> mem.ArenaError!Arena` creates a positive-size hosted arena
  with one block of the system allocator `heap`. Use `try` to bind it locally, return it from a factory or initialize a record field. Zero gives `InvalidArenaSize` (`invalid arena size`);
  allocation failure, requests above 64 MiB or exhausted arena slots give
  `OutOfMemory` (`allocation failed`).
- `buffer.reserve(T, mut arena, capacity: usize) -> mem.Error!Buffer(T)` reserves storage
  for a supported finite storage element type, including nested owners. The
  initialized prefix starts empty. Existing
  buffer push/pop/replace/swap-remove operations apply. Growth allocates within
  the buffer's original arena, even when another arena is in scope.
- `arena_remaining(mut arena) -> usize` reports unused bump-budget bytes.
- `arena_reset(mut arena)` resets the bump position only after all dependent
  owners have actually been cleaned up and no dependent view remains live.
  It is a standalone statement on the directly constructed local name.

## Transferring fresh storage

A factory can return a newly created hosted arena with `return try arena(mut heap, size)`.
It can also forward another factory with `return try make(size)`. A record can
own fresh arenas in direct fields. Moving the unopened record transfers its
storage. Consume the record with a destructuring `let`, then move each
immutable arena binding into a mutable local to activate it.

```crk test
import "base:mem"

type Workspace { scratch: Arena }

fn make(size: usize) -> mem.ArenaError!Arena {
    mut heap = system_allocator()
    return try arena(mut heap, size)
}

test "transfer fresh storage" {
    let owned = Workspace { scratch: try make(64) }
    let Workspace { scratch } = move owned
    mut space = move scratch
    assert_equal(arena_remaining(mut space), 64)
}
```

[The transfer fixture](../../tests/pass/arena-transfer.crk) also exercises
partial construction failure. Each initialized field is released once,
including fields discarded before activation. Direct access to the arena
field is forbidden. A mutable local cannot be moved again, even after reset.
Fixed regions and native allocator authorities stay local. An arena-bearing
record cannot be nested or passed as a parameter.

## Active arenas

An active arena cannot be copied, returned, passed by value, moved into a
record or captured by a deferred operation. A helper
may borrow `mut Arena` to allocate and return a rooted buffer; it cannot reset
that parameter. Typed provenance summaries carry owner dependencies through ordinary helpers,
returns, supported record/enum/error wrappers and mutable container stores.
The compiler distinguishes the allocation domain of a container slab from its
elements: extracting a default-allocated child does not borrow the outer slab,
while extracting an arena-allocated child retains that child's domain. Stores
into bindings declared before the required arena are rejected, including stores
hidden inside helpers and normalized mutable iteration. Rooted deferred uses
and persistent scoped mutable aliases remain restricted.

Implicit Arena destruction and reset are checked against actual scheduled
cleanup, including pending expression temporaries. Owners introduced by an
`if`, `for` or `with` setup expression stay live through the compound statement;
`while` condition temporaries are released before its body. A reset is rejected
while any relevant owner, view or temporary remains live.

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
bump space until reset. `clone(mut heap, value)` copies out of the arena, and
`clone(mut a, value)` into it.

There are eight live arena slots per instance. Tokens use four slot bits and
27 generation bits.
A native build with C exports has 256 slots (64 when freestanding),
which threads claim atomically, with eight slot bits and 23 generation bits.
A generation wraps to 1 after the last one, so slots never wear out. The check of a
token that unsafe or provider code kept past the arena's release may therefore miss
once in a full cycle; no safe program can keep one.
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
