# Indexed collection changes

Use replacement to keep the previous owner, extraction to remove and keep it,
and removal to discard it. The [indexed collections example](../../examples/indexed-collections.crk)
uses owning `Buffer(u8)` values so both the old and new values can be read after
a transfer.

## List slots

- `replace(T, mut list, index, item) -> T` stores `item` at `index` and returns
  the old value. Length, capacity and every other slot stay unchanged.
- `swap_remove(T, mut list, index) -> T` returns that value and shortens the
  list by one. If the selected position is not the last, the former last value
  fills the gap. This does not preserve order or shrink capacity.

Both use zero-based indices into the initialized prefix, not spare capacity.
They trap on an invalid index. `pop(T, mut list) -> mem.PopError!T` reports an empty
list as the ordinary error `buffer empty`. The corresponding buffer intrinsics
are `buffer_replace` and `buffer_swap_remove`. Arguments evaluate left-to-right
before the bounds guard; the guard precedes slot mutation. Traps bypass owner
cleanup and defers. Ordinary `E!T` errors retain deterministic cleanup.

## Map and set keys

All three map operations work on both copyable and owning storable values.
They do not insert entries or resize storage.

| `core.map` call | Existing key | Missing key |
| --- | --- | --- |
| `update(V, mut map, key, value) -> map.Error!V` | Stores `value` and returns the previous value. The stored key and entry count stay unchanged. | Returns `key not found` and drops the offered value. |
| `take(V, mut map, key) -> map.Error!V` | Removes the entry, drops the stored key and returns the value. | Returns `key not found`. |
| `remove(V, mut map, key) -> bool` | Removes the entry, drops both key and value, and returns `true`. | Returns `false`. |

`update` validates the offered key first. Invalid UTF-8 produces `invalid UTF-8`
and drops the offered value without changing the map. `take` and `remove` use
bytewise lookup and treat invalid UTF-8 as absent. `core.set.remove(mut set, key)`
also uses bytewise lookup and returns whether a member was present and removed.

The operations themselves do not allocate. A supplied argument expression can
still allocate or return an ordinary error before the operation runs. If you
do not need the extracted value, call `remove` directly.

```uni
import "core:map"

fn discard_payload() -> map.Error!bool {
    mut heap = system_allocator()
    mut values = try map.new(Buffer(u8), mut heap, 1)
    let key = [1]u8 {107}
    try map.add(Buffer(u8), mut values, key, try buffer_fill(mut heap, 1, 7 as u8))
    return map.remove(Buffer(u8), mut values, key)
}
```

## Run the example

```sh
python crank run examples/indexed-collections.crk
```

```text
list old 4 removed 9 remaining 5
map old 7 taken 8 size 0
set removed true again false size 0
live 0
```
