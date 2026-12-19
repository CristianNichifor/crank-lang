# Bounded channels

`core:sync` provides a typed FIFO with one sender and one
receiver. Operations return immediately with a value, success or a typed
`sync.Error`. They never wait for another task. The same calls work in
ordinary sequential code, in a sequential task scope and on a native pool.

```crk test
import "base:mem"
import "core:sync"

test "last message survives the sender" {
    mut heap = system_allocator()
    mut space = try arena(mut heap, 4096)
    let ch = try sync.channel(2, mut space)
    let tx = try sync.sender(ch)
    let rx = try sync.receiver(ch)
    try sync.send(tx, 7)
    try sync.send(tx, 8)
    try sync.close_sender(tx)
    assert_equal(try sync.receive(rx), 7)
    assert_equal(try sync.receive(rx), 8)
}
```

## Choosing the message type

Use `sync.channel_of(T, capacity, mut allocator)` for a `sync.TypedChannel(T)`.
The accepted message types are `bool`, `usize`, and the signed and unsigned
8-, 16-, 32- and 64-bit integers. Each message occupies one atomic cell
of its own width. The constructor rejects floats, records, owners and
other unsupported types at compile time. Sending a different type requires
an explicit conversion.

```crk test
import "core:sync"

test "signed samples" {
    mut heap = system_allocator()
    let ch = try sync.channel_of(i16, 8, mut heap)
    let tx: sync.TypedSender(i16) = try sync.sender(ch)
    let rx: sync.TypedReceiver(i16) = try sync.receiver(ch)
    try sync.send(tx, -32768)
    assert_equal(try sync.receive(rx), -32768)
}
```

`sync.channel(capacity, mut allocator)` is shorthand for the `u64` case.
`sync.Channel`, `sync.Sender` and `sync.Receiver` are aliases for the
corresponding `u64` types. All operations infer the message type from the
channel or endpoint. See the [signed byte task example](../../tests/pass/sync-channel-typed.crk)
for a producer and consumer using separate endpoints.

## Capacity and lifetime

The constructor allocates the backing storage.
Zero capacity and overflow of the slot count fail with `InvalidCapacity`.
An allocation failure returns `OutOfMemory`. The channel stores four atomic
`u64` control words inline. Its buffer holds one spare slot and one slot
per message, each an atomic cell of the selected type.
Operations after construction do not grow the buffer or allocate.

Call `sync.sender(ch)` and `sync.receiver(ch)` in either order. The channel
grants each end once. Further requests fail with `AlreadyTaken`, including
after closure. The two endpoints are distinct owners. Each borrows
the backing storage for its lifetime, so the compiler rejects copying an
end or releasing storage under a live end.

Dropping an end closes it. Cleanup may run at the last use, before the end
of its block. To close at a specific point, use `try sync.close_sender(tx)`
or `try sync.close_receiver(rx)`. Closing an already closed end returns
`Closed`. Dropping an explicitly closed end is harmless.

## Outcomes

| Operation | Success | Checked failure |
| --- | --- | --- |
| `sync.send(tx, value)` | Appends one message | `Full` when no space remains, `Closed` when either end has closed |
| `sync.receive(rx)` | Removes the oldest message | `Empty` while a sender may still publish, `Closed` after the sender closes and the buffer drains, or immediately if the receiver closes |

Closing the receiver abandons queued messages. Before the receiver is
claimed, the sender can fill the ring. Before the sender is claimed, an
empty receive returns `Empty`.

Use one producer and one consumer. A task may take its end by `ref`.
One operation at a time can hold each end. Overlapping operations on
the same end, including close, can return `Busy`. A failed operation
leaves the queue unchanged. The channel uses sequentially consistent
operations on `base:atomic` cells. The sender writes each slot before
publishing the new tail. The receiver reads each slot before publishing
the new head.

Whether a nonblocking operation finds a message or space can depend on
scheduling. Avoid spinning on `Empty` or `Full`. A sequential executor
runs the first task to completion before the second can help. The
[task example](../../tests/pass/sync-channel-tasks.crk) preloads half
the ring so each task can finish first.
