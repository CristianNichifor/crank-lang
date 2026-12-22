# Bounded double-ended queues

Import `"core:deque"` for a ring of copyable values. Use `push_back` with
`pop_front` for a FIFO queue. Use `push_front` to put an urgent job ahead
of the current work, or `pop_back` to take the most recently appended job.

```crk test
import "core:deque"

test "run the urgent job first" {
    mut heap = system_allocator()
    mut jobs = try deque.new(i32, mut heap, 3, 0)
    try deque.push_back(mut jobs, 10)
    try deque.push_back(mut jobs, 20)
    try deque.push_front(mut jobs, 99)
    assert_equal(try deque.pop_front(mut jobs), 99)
    for i in 0..deque.len(ref jobs) {
        assert_equal(try deque.get(ref jobs, i), 10 + (i as i32) * 10)
    }
    assert_equal(try deque.pop_back(mut jobs), 20)
}
```

`deque.new(T, mut allocator, limit, seed)` creates an empty `deque.Deque(T)`
with exactly `limit` slots. Omit `T` when the seed supplies the element type.
Construction uses `buffer.fill` to initialize all slots with copies of the
seed and propagates `mem.Error` on allocation failure. The seed never counts
as a queued value. The deque owns its buffer and releases it on cleanup.

| Operation | Result |
| --- | --- |
| `len(ref jobs)`, `capacity(ref jobs)` | Number of live entries and fixed limit, respectively, as `usize` |
| `push_front(mut jobs, value)`, `push_back(mut jobs, value)` | Insert a copy or fail with `deque.Error.Full` |
| `front(ref jobs)`, `back(ref jobs)` | Copy the first or last item or fail with `deque.Error.Empty` |
| `pop_front(mut jobs)`, `pop_back(mut jobs)` | Remove and return the first or last item or fail with `deque.Error.Empty` |
| `get(ref jobs, index)` | Copy the item at a zero-based offset from the front or fail with `deque.Error.IndexOutOfRange` |
| `clear(mut jobs)` | Remove all entries and retain capacity |

Qualify each operation with `deque.`. After construction every operation
takes constant time for a fixed element type and needs no new storage.
Failed operations leave all entries in order. With a zero limit every push
fails with `Full` and every pop fails with `Empty`. Removing entries leaves
their bytes in unused slots until overwritten.
