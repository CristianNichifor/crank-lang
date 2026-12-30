# core.map

A string-keyed table. Keys are valid UTF-8; the map stores their bytes, not a
`Text`. Lookups compare bytes.

| Call | Contract |
| --- | --- |
| `new(V, mut a, n) -> map.Error!Map(V)` | Room in the index for `n` keys, at least four, and in the entries for `n` when `n` is four or more. More than 1048576 is `map too large`; the map can still grow past it. Every slab is in `a` for as long as the map lives. |
| `len(V, m) -> usize` | Entry count. |
| `contains(V, m: ref Map(V), key: []u8) -> bool` | Bytewise lookup, no validation: an invalid slice matches no stored key. |
| `get(V, m: ref Map(V), key) -> map.Error!ref V` | Any `V`. Borrows the stored value; `key not found` when absent. A typed `let n: i32 = try map.get(m, key)` or any value position copies a copyable value. |
| `get_key_ref(V, m: ref Map(V), key) -> map.Error![]u8` | Borrows the stored key bytes. |
| `pairs(V, m: ref Map(V)) -> Pairs(V)` | Borrows the map for read-only iteration over matching keys and values. |
| `key_of(V, m: ref Map(V), entry) -> []u8` | The key of an entry from a `for` loop over the same map. |
| `add(V, mut m, key, value) -> map.Error!void` | Any `V`. Validates the key first (`invalid UTF-8`); an existing key is `duplicate key`. The value is dropped once on every error. |
| `set(V, mut m, key, value) -> map.Error!void` | Any `V`. Insert or overwrite. An overwritten value is dropped once, and every error drops the offered value once. |
| `get_or_add(V, mut m, key, value) -> map.Error!mut V` | Any `V`. The stored value, after inserting `value` when the key is absent; a value not inserted is dropped once. Write through it with `let n = mut try map.get_or_add(mut m, key, 0)` then `n += 1`; a `Buffer` value can be pushed to in place. One hash and one lookup; a key that is already stored is neither validated nor copied, and allocates nothing. An absent invalid key is `invalid UTF-8`. |
| `update(V, mut m, key, value) -> map.Error!V` | Any `V`. Replaces only an existing value and returns the previous value. The key and count stay unchanged. Returns `invalid UTF-8` or `key not found` and drops the offered value on error. |
| `take(V, mut m, key) -> map.Error!V` | Any `V`. Removes the entry, drops the stored key and returns its value. Returns `key not found` when absent. |
| `take_ordered(V, mut m, key) -> map.Error!V` | Like `take`, preserving the relative order of every remaining entry. |
| `remove(V, mut m, key) -> bool` | Any `V`. Removes the entry and drops both its key and value. Returns `true` when removed or `false` when absent. |

`add`, `set` and `update` reject an invalid key with `invalid UTF-8`; `add` and
`set` validate only a key they are about to insert, since an invalid key equals
no stored key. `contains`, `get`, `take`, `take_ordered` and `remove` compare
bytes without validating, so an invalid key is absent. `update`, `take`,
`take_ordered` and `remove` allocate nothing and retain the existing capacity.
All three removal operations decrement the count on success.

Inserts can also return `allocation failed`. If the entry count is already at
2147483648, or the live keys would pass 4 GiB, insertion returns `map too large`. Every error leaves the
**logical** map unchanged.

## Iteration

`for entry in m` gives every entry once: `entry.value` and `map.key_of(m, entry)`.
`for mut value in m` gives each value to change. The order is insertion order
until the first successful `take` or `remove`. These operations move the last
entry into the removed one's place. `set`, `update` and growth keep the
order of existing entries. Use `take_ordered` for every removal to retain insertion
order. Reinserting an absent key always appends it.

When a loop needs both fields, bind the result of `map.pairs` first.
The loop gets the stored key bytes and a shared reference to the value
from the same entry. It visits entries in the same order as `for entry in m`.
No key or stored value is cloned. The map stays borrowed while the iterator
or any loan from it is live. A helper taking a map by `ref` may return
a pair or key from a loop over `let rows = map.pairs(counts)`. The result
borrows the caller’s map and can outlive the local iterator.

```crk test
import "core:map"

test "count the bytes represented by the entries" {
    mut heap = system_allocator()
    mut counts = try map.new(u64, mut heap, 2)
    try map.set(mut counts, "a", 3)
    try map.set(mut counts, "bc", 2)
    let pairs = map.pairs(counts)
    mut total: u64 = 0
    for pair in pairs {
        total += (pair.key.len as u64) * pair.value
    }
    assert_equal(total, 7)
}
```

For a map of buffers, `view(pair.value)` borrows the stored bytes. See
[HTTP compaction](../../applications/http_service/items.crk) and
[CSV ranking](../../applications/csv_counts/main.crk).

`take_ordered` keeps the order by moving the entries that follow the removed
one, in place and with no additional allocation. [Ordered removal](#ordered-removal)
gives its cost. See the [owned value example](../../tests/pass/map-ordered.crk).

A program never sees an entry move during its own loop: the loop borrows the map,
so a removal, an insert or any other change in its body is refused (E112 for
`for`, E172 for `for mut`). To remove while walking, collect the keys first and
remove them after the loop.

## Layout and cost

| Slab | Content |
| --- | --- |
| entries | value, key position and length, 32 hash bits; back to back |
| keys | the bytes of every key, back to back |
| index | a power of two of 8-byte slots: 32 hash bits and an entry position |

A lookup probes the index from the key's hash, compares key bytes only where the
32 hash bits agree, and stops at an empty slot. The index doubles above half
full and is filled again in entry order from the stored hash bits, so growth
never reads a key. An insert allocates only when a slab is full.

The hash is [`hash_bytes_unstable`](text.md): unstable, non-cryptographic, no
collision resistance, and a fixed default seed. Keys that collide make every
operation O(n) and n inserts O(n^2). Correctness never depends on the hash.

## Removal

All three removal operations close the gap in the index and in the entries, and leave
the key's bytes behind, marked as removed. The bytes are reclaimed when the key
slab is full, at least half of it belongs to removed keys, and the removed bytes
are at least as many as the index has slots, so a map with many keys does not
walk its entries for a few bytes. They are also reclaimed when the slab
cannot grow. The live keys move down in place, in one walk over the entries and
one over the key bytes, whatever the lengths of the keys: this needs no second
buffer and leaves the index alone. Until then the key slab holds the live bytes,
the removed bytes and its spare room.

### Ordered removal

`take_ordered` begins as `take` does: one lookup, the last entry moved into the
gap, and the index closed up. A missing key is `key not found` before anything
changes. The rest depends on `moved`, the number of entries that followed the
removed one. Below, `n` is the entry count after the removal and `slots` is the
index capacity.

| `moved` | Work added to `take` |
| --- | --- |
| 0 or 1 | None. The order is already kept. |
| 2 or more | `moved - 1` swaps of neighbouring entries return the former last entry to the end. Then the index positions of the `moved` entries are repaired. |

The repair is one of two walks. The choice uses the counts only, never the
hashes:

| Walk | Chosen when | Index slots read |
| --- | --- | --- |
| per entry | `moved <= slots / n`, in whole-number division | at most `moved * n` |
| full scan | otherwise | `slots` |

The per-entry walk finds each moved entry's slot on that entry's own probe run,
starting at the first slot for its hash. It stops at the slot, so a short run
costs fewer reads. A run has no empty slot, so it holds at most `n` slots: that
gives the `moved * n` bound, and the condition keeps the bound within `slots`.
The full scan reads every slot once and adjusts the positions it meets. Either
way the repair reads at most `slots` index slots and no key bytes.

In an index of 32 slots holding 12 entries, removing the tenth leaves `n` at 11
and `moved` at 2. `32 / 11` is 2, so two runs are walked. Removing the first
instead leaves `moved` at 11, so the index is scanned.

While the index is at most half full, `slots / n` is at least 2, so removing the
third entry from the end takes the per-entry walk. A removal nearer the front
takes it only when the index is large for its entries, as after `new` with a
large `n` or after many removals. An index that could not grow can be fuller,
and then every repair is the scan.

Colliding keys do not change the choice or its bound. `moved * n` is already the
case in which every key shares one run, so the per-entry walk is chosen only
when that case fits within `slots`. When it does not fit, the full scan is the
fallback, and its cost does not depend on the hashes. Collisions still cost the
steps shared with `take`: the lookup and closing the index are O(n) when the keys
collide, as described under [Layout and cost](#layout-and-cost).

## Growth and failure

Every slab doubles, with one exact retry for entries and keys when the larger
request fails. The old slab is live until the new one is filled. An index that
cannot grow keeps working while one slot stays empty, so inserts go on, slower.
A failed insert leaves the logical map unchanged, but private storage may be
larger.

`get` and `get_key_ref` results keep the map borrowed: an insert, removal or
move of the map while one is live is refused (E172), and one from a local map
cannot be returned (E171). A `get_or_add` result keeps the map lent: reading the
map is allowed, changing it or lending it `mut` again is refused (E715) until
the result's last use. `Entry` is module-private.

[Indexed collection changes](indexed-collections.md) shows how `update`, `take`
and `remove` handle owning values.

[Example](../../examples/map-words.crk) output, identical on all four engines:

```text
grow sum 1226 live 0
collisions sum 36 live 0
duplicate, live same true
invalid key, live same true
owning len 6 live 0
empty 0
too large
```

## Arena storage

`new` puts all three slabs in `a`, and each keeps that domain when it grows.
There is no separate insert for arenas: `add`, `set` and the others are the same
for every map. Values keep their own domains.

Growth in an arena leaves the old slab's bytes used until the arena is reset, so
size `n` for the expected keys. See [Arena collections](arena-collections.md) and
[the borrowed lookup contract](borrowed-lookup.md).
