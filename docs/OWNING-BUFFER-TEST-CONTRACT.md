# Fixed-capacity buffers of owners

`buffer_reserve(Item, capacity: usize) -> !Buffer(Item)` allocates uninitialized backing storage for a concrete named record. The record must contain at least one existing `Buffer(copyable)` leaf, directly or through ordinary records and concrete fixed arrays. Other leaves follow the concrete copyable-data restrictions. Strings, views, contexts, enums, error unions, unresolved generic forms, recursive types and buffers of owning elements are excluded from the element graph. Ordinary arrays, records, variants and error unions may still carry a whole supported buffer through existing ownership transfers.

Reservation checks the target’s padded element stride against the 64 MiB request limit before multiplication. Zero capacity yields a null, empty owner and adds zero live allocations. Positive capacity owns one allocation immediately, even when its logical length is zero. Allocation failure returns the ordinary `allocation failed` error.

`buffer_push(mut items, item) -> !void` evaluates the destination place once and keeps it exclusively borrowed while it evaluates the offered item once. A named owner requires `move`; a fresh owning expression can transfer directly. An argument that propagates an error exits before insertion. Ordinary unwinding releases any partially constructed argument and the destination’s committed prefix according to their respective scopes.

Each successful push transfers the element into slot `len`, disarms the temporary, then increments `len`. No intervening operation can fail. A full push destroys the offered owner before returning `buffer full`. This applies to zero capacity as well. A named owner is consumed on both outcomes. The caller may catch the error and keep using the original prefix. During normal destruction, typed cleanup visits exactly the indices from zero through `len - 1` in ascending order, then releases the backing block. Bytes beyond `len` carry no ownership, even if a previous allocation left bytes resembling a live value. A whole-buffer move transfers the prefix and release obligation together.

Only initialized indices are addressable. Supported observations include the collection length and read-only scalar projections through an element, such as a scalar field, the length of an inner buffer or a byte in it. Element replacement, mutation through a projection, partial moves and aggregate extraction remain outside this slice. The subsequent [scoped borrowed-access extension](BORROWED-ACCESS-CONTRACT.md) permits read-only iteration and views of copyable inner storage while retaining the original owner; views of owning elements remain unsupported. `clone`, `buffer_fill` and numeric zero construction retain their existing restrictions. Only the private owning-element descriptor gains capacity. [Buffer construction and element lifetime](BUFFER-FOUNDATION.md)

## Independent checks

| Scenario | Evidence |
| --- | --- |
| Partial initialization | Abort after zero, one and several pushes, including a failure after constructing the first nested owner of the next item. Observe the committed length in a defer and zero live allocations after unwind. |
| Full insertion | Count both argument evaluations, inspect allocation count from the catch branch, and check the existing prefix. Test a moved named item, a fresh item, and zero capacity. |
| Move and cleanup | Move a populated buffer through a returned aggregate or error result and recover the same values. Drop a nonzero empty reservation and reuse dirty backing storage without touching the tail. |
| Bounds and restrictions | Index into spare capacity must trap. Reject use after failed push, duplicate owners, nested loans and mutation through projections, plus overlap between the held destination and a later call. |
| Allocation and ABI | Check oversized and wrapping counts, bounded Wasm growth failure, repeated instance recovery after ordinary errors and independent layouts for owning and copyable buffers. |
| Backend agreement | Run accepted source on interpreter, native, Clang Wasm and direct Wasm. Run native leak, address and undefined-behavior checks after compiler freeze. |
