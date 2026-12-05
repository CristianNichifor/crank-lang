# core.set

A set of valid UTF-8 keys over a private `Map(bool)` ([MAP.md](MAP.md)). Keys are
stored as owned [`Text`](TEXT.md) copies. Import with
`import core.set.{Set,create,insert,has,remove,size}`. There is no iteration,
union or clear.

| Call | Contract |
| --- | --- |
| `create(buckets: usize) -> !Set` | As `Map.new`: `0` is one bucket, more than 1048576 is `map too large`, otherwise rounded up to a power of two. |
| `insert(mut s, key: []u8) -> !bool` | Validates UTF-8 first (`invalid UTF-8`, no change). `true`: newly inserted. `false`: already present; nothing is allocated and the size is unchanged. |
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

[Indexed collection changes](INDEXED-COLLECTIONS.md) includes a removal example.

[Example](../examples/set-words.uni) output, identical on all four engines:

```text
fresh 12 again 0 size 12 no allocation true
accent true false true 13
has true false false
invalid key rejected, size 13 live same true
size 13 live 0
too large
```
