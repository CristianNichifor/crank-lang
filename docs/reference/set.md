# core.set

A set of valid UTF-8 keys over a private `Map(bool)` ([docs/reference/map.md](map.md)). Keys are
stored as owned [`Text`](text.md) copies. Import with
`import core.set.{Set,create,insert,has,remove,size}`. There is no iteration,
union or clear.

| Call | Contract |
| --- | --- |
| `create(buckets: usize) -> map.Error!Set` | As `Map.new`: `0` is one bucket, more than 1048576 is `map too large`, otherwise rounded up to a power of two. |
| `create_in(mut a, buckets) -> map.Error!Set` | Same bounds as `create`; fresh map slabs use `a`. |
| `insert_in(mut a, mut s, key: []u8) -> map.Error!bool` | Same validation and duplicate behavior as `insert`; fresh keys, buckets and rehash scratch use `a`. |
| `insert(mut s, key: []u8) -> map.Error!bool` | Validates UTF-8 first (`invalid UTF-8`, no change). `true`: newly inserted. `false`: already present; nothing is allocated and the size is unchanged. |
| `has(mut s, key: []u8) -> bool` | Bytewise lookup, no validation: an invalid slice is absent. |
| `remove(mut s, key: []u8) -> bool` | Bytewise lookup with no UTF-8 validation. Returns `true` and releases the stored key if present. Returns `false` if absent, including an invalid slice. Does not allocate or shrink capacity. |
| `size(mut s) -> usize` | Number of keys. |

`allocation failed` and `map too large` (entry count at the integer limit,
checked before any change) are the other errors from `insert`. Every error leaves
the logical contents unchanged; after a failed growth attempt the private storage
may be larger. All calls except `create` take the set as `mut`, an exclusive
borrow.

Hash, growth and cost are those of the map: an unstable, non-cryptographic hash,
growth at `count >= 2 * buckets`, and O(chain) per call with no worst-case or
adversarial guarantee. A duplicate is found before any allocation.

[Indexed collection changes](indexed-collections.md) includes a removal example.

[Example](../../examples/set-words.crk) output, identical on all four engines:

```text
fresh 12 again 0 size 12 no allocation true
accent true false true 13
has true false false
invalid key rejected, size 13 live same true
size 13 live 0
too large
```

## Explicit arena allocation

`create_in` and `insert_in` expose the map's explicit arena allocation policy.
The supplied arena controls fresh storage; existing slabs grow in their original
domains. It can differ from earlier insertion arenas, so a set may safely own
storage from several domains. Ordinary `create` and `insert` retain their default
allocation policy. Duplicates are detected before allocation in both variants.

Logical rollback does not restore bump space consumed by successful preparation.
Removal releases the key owner but does not reclaim its arena budget. Reset must
wait for all dependent owners and views, including the set's remaining slabs.
See [Arena collections](arena-collections.md).

The current lowering retains nongeneric imported functions. Because `create_in`
and `insert_in` are nongeneric, importing `core.set` selects the arena-capable
hosted runtime even when only the default methods are called. Those methods
still allocate in the default domain, but the generated runtime and native
allocation headers differ from a program without Arena support.

## Shared borrowed lookup

`get_ref(set: ref Set,key: []u8) -> !ref Text` borrows the stored Text key without
allocation or ownership transfer. Missing and invalid queries return
`key not found`. The result retains the Set; the query slice does not back it.
See [the borrowed lookup contract](borrowed-lookup.md) for status and restrictions.
