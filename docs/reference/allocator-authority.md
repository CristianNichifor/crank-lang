# Explicit allocator authority

> **Design decisions superseded** by [docs/design/memory-design.md](../design/memory-design.md) (2026-12-10), the design authority for allocators, memory bounds, profiles and the failure model. This file remains the reference for implemented behaviour.

`Allocator` is a borrowed formal parameter, not a storable allocator object:

```
fn storage(source: mut Allocator, n: usize) -> mem.Error!Buffer(u8) {
    return buffer_reserve(u8, mut source, n)
}
mut heap = system_allocator()
mut heap = system_allocator()
mut local = try arena(mut heap, 4096)
let a = try storage(mut heap, 8)
let b = try storage(mut local, 8)
```

A direct mutable SystemAllocator local/parameter, Arena local/parameter, or Allocator parameter can supply authority. A fixed-region Arena uses the same interface. Authority cannot be copied, returned, embedded in a record/container, cast, compared or captured by defer. `Allocator` is admitted as a mutable formal and as the local that `allocator_of` makes. It cannot reset or destroy the provider. `system_allocator()` creates an opaque zero handle without allocating storage.

`buffer(T, mut source, n)`, `buffer_fill(mut source, n, value)`, `buffer_reserve(T, mut source, n)`, `clone(mut source, value)`, `slab_reserve(T, mut source, n)`, `bytebuf_with_capacity(mut source, n)` and `read_stdin(mut source)` select fresh allocation storage. A call that names no allocator is E108; none falls back to the system heap. `arena(mut heap, bytes)` takes the block of an arena from a system allocator; an arena in another provider is E172. Existing growth and destruction follow each block's original provider, not the current argument. A System block of zero bytes is null and takes nothing; an arena block of zero bytes charges a header and can fail. The Buffer and ByteBuf descriptor ABI does not gain an allocator field.

## The allocator of an existing owner

`mut space = allocator_of(mut owner)` gives the allocator that holds the block of `owner`, a Buffer, ByteBuf or Slab at a stable place. `buffer_grow` already allocates there; `allocator_of` lets a function make a second block there. At run time it reads the provider from the header of the block. An empty system block has no header and means the system heap; an empty arena block has one.

- It must be bound to a `mut` local of its own and passed as `mut space`. It cannot be copied, stored, returned, captured by `defer`, reset or ended.
- It needs `mut` access to the owner. While `space` is used later, changing, moving or dropping the owner, or the record that holds it, is E172. Reading it is allowed.
- What it allocates has the lifetime of the owner's arena: the checker follows it through calls, generics, records and error exits. A function that returns such a block returns storage of its parameter's arena.
- Two tasks may not use it on owners in one arena, as they may not share the arena itself.
- The effect report lists `allocation:allocator_of`, and `allocates_from` names the owner it came from.

## Library and lifetime

Every constructor in `core:` and `base:` takes `allocator: mut Allocator` after its types: List, Map, Set, the key-policy Map/Set, Text, ByteBuf and the config parsers receive the same three providers. A function that adds to a container takes none and allocates where the container is. No library function calls `system_allocator()`; `tests/test_no_hidden_heap.py` checks this for all of base and core. A mixed-domain container retains every child's lifetime requirement while each child's own header routes cleanup.

Lifetime provenance and resource effects are separate. Returned or stored arena owners retain their provider roots through checked call summaries, and actual cleanup is verified before reset or provider destruction. System-owned values have no scoped lifetime dependency, but their allocating calls still count as System effects. Freestanding validation accepts only reachable fixed-region allocation paths and rejects system, hosted or unknown sources. Resulting Wasm is checked for zero imports, zero memory.grow and fixed memory limits.

This is provider polymorphism over a closed set, not arbitrary allocator callbacks. It introduces no ambient `using` routing, `capset`, vtables or user-provided deallocator ABI. Those require separate contracts.
