# core.map

A bounded string-keyed table. Keys are valid UTF-8 bytes copied into one
map-owned key buffer; each entry records where its key starts, its length and
its hash. Removing an entry leaves its key bytes in the buffer; an insert
compacts the buffer in place once removed bytes reach both the live key bytes
and the bucket count, using a scratch copy of the live keys.
Lookups compare bytes and buckets are chained. There is no iteration or
ordering guarantee.

| Call | Contract |
| --- | --- |
| `new(V, n) -> !Map(V)` | `n == 0` gives one bucket; more than 1048576 fails with `map too large`; otherwise `n` rounds up to a power of two. |
| `new_in(V, mut a, n) -> !Map(V)` | Same bucket bounds as `new`; allocates fresh outer and bucket slabs in `a`. |
| `add_in(V, mut a, mut m, key, value) -> !void` | Same insert-only contract as `add`; fresh key copies, buckets and rehash scratch use `a`. |
| `add_bytes_in(V, mut a, mut m, key: Buffer(u8), value) -> !void` | Same insert-only contract as `add_in`, for a key built in a buffer: copies its bytes into the key buffer and consumes `key`. Every error drops the key buffer and the value once. |
| `add_joined_in(V, mut a, mut m, first: []u8, separator: u8, second: []u8, value) -> !void` | Insert-only for the key `first`, `separator`, `second`, written straight into the key buffer with no joined copy. `separator` must be ASCII. Growth may precede the duplicate check. |
| `set_in(V, mut a, mut m, key, value) -> !void` | Copyable `V`; same insert-or-overwrite contract as `set`, with fresh allocations in `a`. |
| `len(V, mut m) -> usize` | Entry count. |
| `contains(V, mut m, key: []u8) -> bool` | Bytewise lookup, no validation: an invalid slice matches no stored key. |
| `get(V, mut m, key) -> !V` | Copyable `V` only. `key not found` when absent. |
| `add(V, mut m, key, value) -> !void` | Any `V`. Validates the key first (`invalid UTF-8`); an existing key is `duplicate key`. The value is dropped once on every error. |
| `set(V, mut m, key, value) -> !void` | Copyable `V`. Insert or overwrite. |
| `increment(V, mut m: Map(V), key, by: V) -> !V` | Counting maps with an integer value type. Adds `by` to the stored count, or inserts the key with `by`, and returns the new count. One hash and one lookup; a key that is already stored is neither validated nor copied, and allocates nothing. An absent invalid key is `invalid UTF-8`. Overflow traps like any checked `u32` addition. |
| `update(V, mut m, key, value) -> !V` | Any `V`. Replaces only an existing value and returns the previous value. The key and count stay unchanged. Returns `invalid UTF-8` or `key not found` and drops the offered value on error. |
| `take(V, mut m, key) -> !V` | Any `V`. Removes the entry, drops the stored key and returns its value. Returns `key not found` when absent. |
| `remove(V, mut m, key) -> bool` | Any `V`. Removes the entry and drops both its key and value. Returns `true` when removed or `false` when absent. |

`add`, `set` and `update` validate UTF-8 before looking up a key. `contains`,
`get`, `take` and `remove` compare bytes without validating, so an invalid key
is absent. `update`, `take` and `remove` allocate nothing and retain the
existing capacity. `take` and `remove` decrement the count on success.

Inserts can also return `allocation failed`. If the entry count is already at
its integer limit, insertion returns `map too large`. Every error leaves the
**logical** map unchanged.

## Cost and hashing

The hash is [`hash_bytes_unstable`](TEXT.md): unstable, non-cryptographic, no
collision resistance, and a fixed default seed. A bucket is `hash & (buckets - 1)`. Each operation costs O(chain length). The table
doubles when `count >= 2 * buckets` (up to 1048576 buckets), which bounds the
*average* chain only; keys that share a bucket make every operation O(n) and n
inserts O(n^2). Correctness never depends on the hash. The example generates
keys that collide for every table size up to 64 to show this.

## Growth and failure

Growth doubles in place, with three passes. Passes 1 and 2 only reserve
capacity (outer buffer at most `2 * buckets`, each target bucket the exact count
it will receive, one scratch buffer for the longest bucket). Buckets at an index
at or above the active count are empty and unreachable. Pass 3 moves whole
owners into capacity already held and then publishes the new bucket count with
one store; a violated obligation there **traps** (no unwinding), never returns an
error. A failed attempt before pass 3 leaves every entry in place, but private
storage may be larger, so `live_allocations()` may rise. The next insert retries,
rescanning each entry once, so a table that cannot grow pays that scan on every
insert; insertion itself still succeeds. At the maximum size growth is skipped.

Bucket slabs grow geometrically (4, then doubling) with one exact retry only
when the larger request fails.

Lookups take the map as `mut`, an exclusive borrow, so they cannot overlap
another use of the same map. `Entry` and `Bucket` are module-private.

[Indexed collection changes](INDEXED-COLLECTIONS.md) shows how `update`, `take`
and `remove` handle owning values.

[Example](../examples/map-words.uni) output, identical on all four engines:

```text
grow sum 1226 live 0
collisions sum 36 live 0
duplicate, live same true
invalid key, live same true
owning len 6 live 0
empty 0
too large
```

## Explicit arena allocation

`new_in`, `add_in` and `set_in` take an explicit `mut Allocator`. The supplied arena
controls the key buffer created by `new_in`, newly created bucket slabs and
rehash scratch slabs. Growing an existing slab, the key buffer included, uses its
original domain. A table may therefore contain
storage from several arenas and the default allocator; the supplied arena is
not required to match the table's existing slabs. Inserted owning values keep
their own allocation domains. Their storage is transferred, never copied into
the supplied arena.

The default APIs keep their default allocation policy. An ordinary `add` to an
arena-backed map creates new buckets in the default domain, while existing slabs,
the key buffer included, still grow in their original domains. `update`, `take` and
`remove` work across these domains without allocating.

The algorithms are the same in both variants: bucket-count rounding and bounds,
rehash at `count >= 2 * buckets`, three rehash phases, bucket capacity starting at
4 and doubling, and the same exact-capacity fallback. A failed operation leaves
the logical contents unchanged, but successful preparation allocations can consume
arena budget. Releasing a key, scratch buffer or old slab does not reclaim bump
space; only reset after all dependent owners and views have finished does so.
Even an empty bucket consumes a 16-byte arena header.

See [Arena collections](ARENA-COLLECTIONS.md) for lifetime and budget details.

## Shared borrowed lookup

`get_ref(V,map,key)` borrows a stored value. A view cannot sit in an error union,
so the stored key takes two calls: `find_key(V,map,key) -> !KeySpan` locates it
and `key_bytes(V,map,span) -> []u8` borrows its bytes from the key buffer. Both
lookups take `ref Map(V)` and report `key not found` on absence. They allocate nothing and do not consume query bytes.
Existing mutable/copy-returning APIs remain unchanged. The entire result pins
the map and its backing domains; mutation and relocation are excluded while
a dependent reference is live. See [the borrowed lookup contract](BORROWED-LOOKUP.md)
for implementation/validation status and restrictions.
