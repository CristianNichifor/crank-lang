# Buffers of owners

> Historical slice contract. The [storage operational contract](operational-contract.md)
> supersedes the earlier element-admission, descriptor and move restrictions below:
> copyable enums are admitted, every Buffer has capacity, complete-local copyable
> moves preserve the source, and explicit call-scoped mutable projections are supported.
> Owning enums and finite nested owning containers are now admitted by section 8
> of that contract; replacement and indexed extraction remain deferred.
> `buffer_reserve` now also names its allocator, after the element type.

`buffer_reserve(Item, capacity: usize) -> mem.Error!Buffer(Item)` allocates uninitialized backing storage for a concrete named record. The record must contain at least one existing `Buffer(copyable)` leaf, directly or through ordinary records and concrete fixed arrays. Other leaves follow the concrete copyable-data restrictions. Views, contexts, enums, error unions, unresolved generic forms, recursive types and buffers of owning elements are excluded from the element graph. Ordinary arrays, records, variants and error unions may still carry a whole supported buffer through existing ownership transfers.

Reservation checks the target’s padded element stride against the 64 MiB request limit before multiplication. Zero capacity yields a null, empty owner and adds zero live allocations. Positive capacity owns one allocation immediately, even when its logical length is zero. Allocation failure returns the ordinary `allocation failed` error.

`buffer_push(mut items, item) -> mem.Error!void` evaluates the destination place once and keeps it exclusively borrowed while it evaluates the offered item once. A named owner requires `move`; a fresh owning expression can transfer directly. An argument that propagates an error exits before insertion. Ordinary unwinding releases any partially constructed argument and the destination’s committed prefix according to their respective scopes.

Each successful push transfers the element into slot `len`, disarms the temporary, then increments `len`. No intervening operation can fail. A full buffer grows first (SPEC.md, `buffer_push`); when that is refused, the offered owner is destroyed before `allocation failed` is returned. A named owner is consumed on both outcomes. The caller may catch the error and keep using the original prefix. During normal destruction, typed cleanup visits exactly the indices from zero through `len - 1` in ascending order, then releases the backing block. Bytes beyond `len` carry no ownership, even if a previous allocation left bytes resembling a live value. A whole-buffer move transfers the prefix and release obligation together.

Only initialized indices are addressable. Supported observations include the collection length and read-only scalar projections through an element, such as a scalar field, the length of an inner buffer or a byte in it, and copies of plain (copy-kind, non-owning) fields (SPEC.md, borrowed references). Element replacement, mutation through a projection, partial moves and aggregate extraction remain outside this slice. The subsequent [scoped borrowed-access extension](borrowed-access-contract.md) permits read-only iteration and views of copyable inner storage while retaining the original owner; views of owning elements were excluded from that slice and are covered by the later [owning-slice contract](owning-slices.md). `clone`, `buffer_fill` and numeric zero construction retain their existing restrictions. Only the private owning-element descriptor gains capacity. [Buffer construction and element lifetime](buffer-foundation.md)

## Extraction and explicit growth

`buffer_pop(mut items) -> mem.PopError!Item` captures one exclusive destination place. An empty buffer returns `buffer empty` without releasing its reservation. Otherwise it transfers the last initialized element into the result, disarms the slot and decrements length without intervening fallible work. It does not allocate or release backing. The returned element has sole ownership and follows ordinary result, discard, argument and return cleanup rules.

`buffer_grow(mut items, min_capacity: usize) -> mem.Error!void` captures the destination before evaluating capacity once. A request at or below existing capacity is a no-op; growth never shrinks. Larger requests use the same padded-stride and 64 MiB per-allocation checks. The new logical capacity is the requested minimum, with no automatic geometric growth policy.

Growth allocates while the old slab and children remain live. It relocates exactly the initialized prefix without cloning or destroying children, publishes the new backing and capacity with length unchanged, then raw-releases only the old slab. An empty prefix is not copied. Fallible interpreter staging also precedes mutation. Oversize or allocation failure returns `allocation failed` and preserves the descriptor, prefix and child owners. Allocation success still depends on available blocks and existing allocator fragmentation; total free bytes alone do not guarantee success. Peak memory includes both slabs.

Both operations are restricted to eligible owning-record buffers. Live borrowed aliases and views prevent mutation under existing origin rules. Freestanding builds reject both operations. The [growth example](../../examples/owning-buffer-growth.crk) demonstrates pop, preserved values and final cleanup.

`buffer_capacity(items) -> usize` reads the logical reserved capacity of an eligible owning-record buffer. The operand is evaluated once and remains subject to ordinary read access and temporary cleanup. Capacity spans initialized and spare slots. It remains unchanged by pop, including pop on an empty reservation. Allocator rounding and whole-block reuse have no effect on the reported count.

The `core.owned_list` append policy skips growth while a slot is available. When full, it tries twice the capacity if the multiplication fits and the result exceeds the exact minimum. Allocation failure from that larger request triggers one exact-minimum retry. The append keeps ownership of the offered item until it can push it, so a failed append destroys the offered item once and preserves the existing prefix. Repeated exact fallback can require quadratic relocation. [Owned packet report](../reports/owned-packet-report.md)

## Independent checks

| Scenario | Evidence |
| --- | --- |
| Partial initialization | Abort after zero, one and several pushes, including a failure after constructing the first nested owner of the next item. Observe the committed length in a defer and zero live allocations after unwind. |
| Full insertion | Count both argument evaluations, inspect allocation count from the catch branch, and check the existing prefix. Test a moved named item, a fresh item, and zero capacity. |
| Move and cleanup | Move a populated buffer through a returned aggregate or error result and recover the same values. Cleanup a nonzero empty reservation and reuse dirty backing storage without touching the tail. |
| Bounds and restrictions | Index into spare capacity must trap. Reject use after failed push, duplicate owners, nested loans and mutation through projections, plus overlap between the held destination and a later call. |
| Allocation and ABI | Check oversized and wrapping counts, bounded Wasm growth failure, repeated instance recovery after ordinary errors and independent layouts for owning and copyable buffers. |
| Backend agreement | Run accepted source on interpreter, native, Clang Wasm and direct Wasm. Run native leak, address and undefined-behavior checks after compiler freeze. |
