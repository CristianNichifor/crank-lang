# Generational pools

`core.pool` stores values densely and gives callers copyable handles. A handle
identifies one pool, one slot and one slot generation. Removing an entry swaps
the last dense value into its place and updates that value's slot mapping.
Lookup and removal therefore do not depend on dense order.

A handle carries a 64-bit pool identity, a 32-bit slot index and a 32-bit
generation. A pool can address up to 2³² slots, including retired slots.
At that limit insertion can still reuse a free slot. If none is free,
insertion returns `pool.Error.PoolFull` and drops the offered value.
The allocator can run out of memory before the pool reaches this limit.

`pool.new(T, mut allocator)` makes an empty pool. Its storage comes from that
allocator and grows in it, so a pool can live on the system heap, in an arena or
in a fixed region of a freestanding program.

See [generational-pool.crk](../../examples/generational-pool.crk) for an owning
`Buffer(u8)` example. It exercises removal and slot reuse, verifies that stale
and foreign handles fail lookup, and checks that all values and pool storage are
released when its helper returns.

`contains` returns false for a stale or foreign handle. `get` and `remove`
return the ordinary error `invalid handle` (`pool.Error.InvalidHandle`) for either case. A removed slot is
reused in constant time with its generation incremented. At the maximum
generation, removal retires the slot permanently instead of allowing wraparound.
`replace(T, mut pool, handle, value) -> pool.Error!T` swaps the stored value and returns
the previous owner without allocating. The handle and generation remain valid,
so graph edges can keep referring to the same logical node through an update.
For an invalid handle, replacement leaves the pool unchanged and drops the
offered value through ordinary error cleanup.
`get` borrows the stored value from the pool; the borrow cannot outlive the
pool. Values are moved into and out of the pool, so ordinary owner cleanup
applies.

Insertion reserves dense-value and slot capacity before changing the logical
contents. Allocation failure preserves all existing handles and values and
drops the offered value through ordinary error cleanup. Private capacity may
have grown before a later reservation fails. Construction obtains an
`identity_token`; tokens are unique only within their originating runtime
instance. Handles must not be serialized or transferred between instances.
The current implementation is single-threaded.

## Run the example

```sh
python crank run examples/generational-pool.crk
```
