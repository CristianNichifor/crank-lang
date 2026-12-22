# Ordered maps

Use `core:ordered_map` when a traversal must visit entries in key order.
The map uses an AVL tree with two dense buffers, one for links and one for
key-value pairs. Construction reserves both from the supplied allocator.
Updates and iteration need no further tree storage. Keys must implement
`core:sort`'s `Ordered` trait with a stable strict weak ordering.

```crk test
import "core:ordered_map"

test "visit invoice totals in invoice number order" {
    mut heap = system_allocator()
    mut totals = try ordered_map.new(i32, i32, mut heap, 2)
    try ordered_map.set(mut totals, 42, 500)
    try ordered_map.set(mut totals, 41, 200)
    try ordered_map.set(mut totals, 42, 550)
    mut next = 41
    mut sum = 0
    for entry in totals {
        assert_equal(entry.key, next)
        sum += entry.value
        next += 1
    }
    assert_equal(sum, 750)
    let paid = 41
    assert(ordered_map.remove(mut totals, paid))
    assert_equal(ordered_map.len(totals), 1)
}
```

- `new(K, V, mut allocator, limit)` can fail with `mem.Error.OutOfMemory`.
  Zero capacity is valid. `len` counts live entries and `capacity` gives the
  fixed limit.
- `set(mut map, key, value)` takes ownership of both arguments. When neither
  key compares less than the other, the existing key stays and the value is
  replaced, even at capacity. A new key at capacity fails with `Error.Full`
  and drops both arguments.
- `get(map, key)` borrows the value or fails with `Error.KeyNotFound`.
  `remove(mut map, key)` returns whether it dropped an entry. Each successful
  removal frees one slot for reuse. Finish all borrows before mutation.
- Lookup, insertion and removal take logarithmic time in the entry count
  for constant-time comparisons and cleanup. Read-only iteration over
  `Entry(K, V)` takes linear time and constant extra space.

The [fixture](../../tests/pass/ordered-map.crk) covers capacity errors,
repeated compaction, owned values and allocation failure.
