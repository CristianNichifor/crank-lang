# Owning a single value

Import `"core:box"` to store one value in an explicit allocation domain.
A `box.Box(T)` owns one private `Buffer(T)` slot. Moving the box into a
record or returning it transfers the descriptor and keeps the payload in
place. The element rules and lifetime checks are the same as for a
[buffer](buffer-foundation.md). Choose an ordinary record field when the
value can live inline.

```crk test
import "core:box"

test "transfer a boxed value" {
    mut heap = system_allocator()
    mut cell = try box.new(mut heap, 17 as i32)
    assert_equal(box.replace(mut cell, 29 as i32), 17)
    assert_equal(box.take(move cell), 29)
}
```

- `box.new(mut allocator, move item)` reserves one slot. If allocation
  fails, the offered owner is destroyed and the call returns
  `mem.Error.OutOfMemory`. A copyable item can be passed by value.
- `box.inspect(ref cell, fn [](entry: ref Entry) { check_entry(ref entry) })`
  lends the element to a call-scoped visitor. The visitor cannot take it.
- `box.replace(mut cell, move next)` transfers the old item to the caller
  and installs the new one in the same slot.
- `box.take(move cell)` consumes the box, releases its slot and returns
  the item. Ordinary destruction, including on an error path, drops the
  remaining item before releasing the slot.

Only construction allocates the slot. The payload retains its own allocator.
Arena storage follows the arena reclamation rules, so consuming a box
does not reclaim its arena bytes immediately. Neither a box nor its payload
can carry local arena storage out of scope.

The [owning payload example](../../tests/pass/owning-box.crk) transfers
a record containing a byte buffer and exercises allocation failure.
