# core.set

A set of valid UTF-8 keys over a private `Map(bool)` ([docs/reference/map.md](map.md)). The set
stores the key bytes. Import with
`import "core:set"`. There is no iteration,
union or clear.

| Call | Contract |
| --- | --- |
| `new(mut a, keys: usize) -> map.Error!Set` | As `map.new`: room in the index for that many keys; more than 1048576 is `map too large`. All storage is in `a`. |
| `insert(mut s, key: []u8) -> map.Error!bool` | Validates UTF-8 first (`invalid UTF-8`, no change). `true`: newly inserted. `false`: already present; nothing is allocated and the length is unchanged. |
| `contains(s: ref Set, key: []u8) -> bool` | Bytewise lookup, no validation: an invalid slice is absent. |
| `remove(mut s, key: []u8) -> bool` | Bytewise lookup with no UTF-8 validation. Returns `true` and releases the stored key if present. Returns `false` if absent, including an invalid slice. Does not allocate or shrink capacity. |
| `len(s: ref Set) -> usize` | Number of keys. |

`allocation failed` and `map too large` (entry count at the integer limit,
checked before any change) are the other errors from `insert`. Every error leaves
the logical contents unchanged; after a failed growth attempt the private storage
may be larger. `insert` and `remove` borrow the set exclusively.
`contains`, `len` and `get` take a shared reference.

Hash, growth, removal and cost are those of the [map](map.md). A duplicate is
found before any allocation.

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

## Arena storage

`new(mut a, keys)` keeps all of the set's storage in the arena; `insert` is the same for
every set. Reset must wait for the set and every view of it. See
[Arena collections](arena-collections.md).

## Shared borrowed lookup

`get(set: ref Set, key: []u8) -> map.Error![]u8` borrows the stored key bytes.
Missing and invalid queries return `key not found`. The result retains the set;
the query slice does not back it.
