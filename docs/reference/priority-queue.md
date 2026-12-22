# Bounded priority queues

Use `core:priority_queue` when the next item to process is the smallest
according to [`core:sort`](../../core/sort.crk). A queue owns a binary
min-heap in one buffer. Choose its allocator and maximum item count at
creation. No queue operation grows the buffer.

This example picks the earliest deadline. A sequence number breaks ties
between jobs with the same deadline.

```crk test
import "core:priority_queue"
import "core:sort"

type Job { deadline: u32, sequence: u32 }
impl Equal for Job from fields
impl sort.Ordered for Job from fields

test "dispatch by deadline then sequence" {
    mut heap = system_allocator()
    mut pending = try priority_queue.new(Job, mut heap, 3)
    try priority_queue.push(mut pending, Job { deadline: 9, sequence: 1 })
    try priority_queue.push(mut pending, Job { deadline: 5, sequence: 2 })
    try priority_queue.push(mut pending, Job { deadline: 5, sequence: 3 })
    assert_equal((try priority_queue.peek(pending)).sequence, 2)
    assert_equal((try priority_queue.pop(mut pending)).sequence, 2)
    assert_equal((try priority_queue.pop(mut pending)).sequence, 3)
    assert_equal((try priority_queue.pop(mut pending)).sequence, 1)
}
```

## Storage and errors

- `new(T, mut allocator, limit)` reserves space for exactly `limit`
  elements and returns an empty `Queue(T)`. An oversized reservation or
  insufficient storage returns `mem.Error.OutOfMemory`. Zero capacity is
  valid. Even an empty arena buffer needs room for its header.
- `len(queue)` counts live items. `capacity(queue)` returns the fixed limit.
- `push(mut queue, move item)` transfers an owner. For a copyable item omit
  `move`. On `priority_queue.Error.Full` the queue stays unchanged and the
  offered owner is dropped. Check the length first to keep it on refusal.
  The push error type includes `mem.Error` from the buffer operation.
- `peek(queue)` borrows the first item. Finish using that reference before
  mutating the queue. `pop(mut queue)` transfers the first item to the
  caller and frees one slot. Both report `mem.PopError.BufferEmpty` on
  an empty queue.

Push and pop use at most logarithmically many comparisons and swaps.
Length, capacity and peek take constant time. The element must be storable
in a buffer and implement `sort.Ordered` for push and pop. Supply a strict
weak order that stays fixed while items are queued. Reverse the comparison
for largest first. Equivalent items have no insertion-order guarantee.

Read-only `for item in queue` visits each live item once in heap order.
For sorted output, repeatedly pop until the queue is empty.
