# Bounded channels

`core:sync` provides typed FIFOs with one to eight senders and one to eight receivers.
Both single-sender and multi-sender rings support scalars, records and
fixed-width blocks. Operations return immediately with a value, success or
a typed error. They never wait for another task. The same calls work in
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
The accepted scalar message types are `bool`, `f32`, `f64`, `usize`, and the signed and unsigned
8-, 16-, 32- and 64-bit integers. Each message occupies one atomic cell
of its own width. This scalar constructor rejects records, owners and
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

## Multiple producers

Use `sync.multi_channel(T, capacity, senders, mut allocator)` for a single
FIFO shared by one to eight producers. Choose the same scalar types as for
`channel_of`. Capacity applies to the whole ring. Claim each sender with
a different index from zero through `senders - 1`.

```crk test
import "core:sync"

test "the last producer closes after the first" {
    mut heap = system_allocator()
    let ch = try sync.multi_channel(u16, 2, 2, mut heap)
    let first = try sync.multi_sender(ch, 0)
    let second = try sync.multi_sender(ch, 1)
    let rx = try sync.multi_receiver(ch)
    try sync.send_multi(first, 9)
    try sync.close_multi_sender(first)
    try sync.send_multi(second, 12)
    try sync.close_multi_sender(second)
    assert_equal(try sync.receive_multi(rx), 9)
    assert_equal(try sync.receive_multi(rx), 12)
    try sync.close_multi_receiver(rx)
}
```

Each `MultiSender(T)` owns one lease. Closing or dropping it retires only
that index. The receiver reports `Empty` while a declared sender may still
publish, including an unclaimed index. Claim and close any unused sender
to let the receiver observe `Closed` after draining. Closing or dropping the
single `MultiReceiver(T)` abandons the queue. An invalid sender count or
out-of-range index returns `InvalidCapacity`. Duplicate claims, even after
closure, return `AlreadyTaken`.

The channel holds eight additional atomic state words inline. A sender
takes its own lease and then tries the shared publication gate once.
Contention returns `Busy` without changing the ring. Successful sends
publish in gate order. Scheduling can change the order across producers.
The receiver scans at most eight leases before checking the ring.
No operation waits for another endpoint. The [two-task example](../../tests/pass/sync-channel-multi.crk)
retries a contested send after joining both producers.

## Multiple receivers

Use `sync.shared_channel(T, capacity, senders, receivers, mut allocator)`
for a scalar work queue. Each item goes to exactly one successful reader.
Both endpoint counts must be between one and eight. The queue holds one
ring and two inline arrays of eight atomic lease words. Creating another
endpoint never allocates a ring or copies buffered messages.

```crk test
import "core:sync"

test "distribute work and retire a reader" {
    mut heap = system_allocator()
    let ch = try sync.shared_channel(u16, 2, 1, 2, mut heap)
    let tx = try sync.shared_sender(ch, 0)
    let first = try sync.shared_receiver(ch, 0)
    let second = try sync.shared_receiver(ch, 1)
    try sync.send_multi(tx, 17)
    try sync.send_multi(tx, 25)
    assert_equal(try sync.receive_shared(first), 17)
    try sync.close_shared_receiver(first)
    assert_equal(try sync.receive_shared(second), 25)
}
```

`shared_sender` returns the existing `MultiSender(T)`. Claim each
`SharedReceiver(T)` by zero-based index once. Unclaimed indices count
as open. Claim and close unused indices on both sides. Closing or dropping
the final receiver abandons the queue. Closing the final sender allows
receivers to drain the queue before they observe `Closed`.

A receive tries its own lease and the shared read gate once each.
A contending reader gets `Busy` without removing an item. The
[two-consumer example](../../tests/pass/sync-channel-shared.crk) retries
after the join. The queue preserves FIFO order but makes no fairness
promise about which reader wins.

Two related constructors distribute whole messages to competing readers.
They use the same zero-based claims, closure rules and independent gates
as the scalar queue.

| Payload | Create a queue | Claim a sender and receiver by index | Receive and close |
| --- | --- | --- | --- |
| [Record](../../tests/pass/sync-channel-shared-records.crk) | `shared_record_channel(A, B, C, D, capacity, senders, receivers, mut allocator)` | `shared_record_sender`, `shared_record_receiver` | `receive_shared_record`, `close_shared_record_receiver` |
| [Block](../../tests/pass/sync-channel-shared-blocks.crk) | `shared_block_channel(T, width, capacity, senders, receivers, mut allocator)` | `shared_block_sender`, `shared_block_receiver` | `receive_shared_block`, `close_shared_block_receiver` |

Use the same sender operations as for the multiple-producer queues below.
A reader holds the read gate through the last field or cell. A failed
block receive leaves the output untouched, including on `WrongWidth`.

```crk test
import "core:sync"

test "distribute complete byte pairs" {
    mut heap = system_allocator()
    let ch = try sync.shared_block_channel(u8, 2, 2, 1, 2, mut heap)
    let tx = try sync.shared_block_sender(ch, 0)
    let first = try sync.shared_block_receiver(ch, 0)
    let second = try sync.shared_block_receiver(ch, 1)
    try sync.send_multi_block(tx, view("hi"))
    try sync.send_multi_block(tx, view("ok"))
    mut pair = [2]u8 { repeat 0 }
    try sync.receive_shared_block(first, mut pair)
    assert(pair[0] == 'h' and pair[1] == 'i')
    try sync.receive_shared_block(second, mut pair)
    assert(pair[0] == 'o' and pair[1] == 'k')
}
```

## Four-field records

Use `sync.record_channel(A, B, C, D, capacity, mut allocator)` for a
`sync.RecordChannel(A, B, C, D)`. Each of the four field types independently
selects one of the scalar types above. A message is a
`sync.Record(A, B, C, D)` with fields `first`, `second`, `third` and `fourth`,
in that order. The constructor rejects owners, capabilities, borrowed views,
and nested records at compile time. Convert application records to
these four fields explicitly.

```crk test
import "core:sync"

test "last sensor reading survives close" {
    mut heap = system_allocator()
    let ch = try sync.record_channel(u64, u8, i16, bool, 2, mut heap)
    let tx = try sync.record_sender(ch)
    let rx = try sync.record_receiver(ch)
    let reading = sync.Record(u64, u8, i16, bool) { first: 101, second: 7, third: -32, fourth: true }
    try sync.send_record(tx, reading)
    try sync.close_record_sender(tx)
    let value = try sync.receive_record(rx)
    assert_equal(value.first, 101)
    assert_equal(value.second, 7)
    assert_equal(value.third, -32)
    assert(value.fourth)
    try sync.close_record_receiver(rx)
}
```

The `sync.RecordSender(A, B, C, D)` and `sync.RecordReceiver(A, B, C, D)`
endpoints have the same lifetime and checked outcomes as the scalar ends
below. The sender stores all four fields before publishing the tail.
The receiver loads all four before advancing the head, so a slot cannot be
reused midway through a read. Cancellation can prevent a task from starting
or stop it at a cancellation check. It cannot undo a published message.
See the [producer and consumer](../../tests/pass/sync-channel-records.crk)
for a complete example.

### Records from multiple producers

Use `multi_record_channel` with one to eight indexed senders for a shared
FIFO. The ring stores one record per slot. The channel keeps eight producer
states inline, so extra senders need no additional allocation.

```crk test
import "core:sync"

test "the recorder drains both sensors in publication order" {
    mut heap = system_allocator()
    let ch = try sync.multi_record_channel(u64, u8, i16, bool, 2, 2, mut heap)
    let first = try sync.multi_record_sender(ch, 0)
    let second = try sync.multi_record_sender(ch, 1)
    let rx = try sync.multi_record_receiver(ch)
    let sample = sync.Record(u64, u8, i16, bool) { first: 23, second: 7, third: -3, fourth: true }
    let next = sync.Record(u64, u8, i16, bool) { first: 24, second: 2, third: 10, fourth: true }
    try sync.send_multi_record(second, sample)
    try sync.close_multi_record_sender(second)
    try sync.send_multi_record(first, next)
    try sync.close_multi_record_sender(first)
    let a = try sync.receive_multi_record(rx)
    let b = try sync.receive_multi_record(rx)
    assert_equal(a.first, 23)
    assert_equal(b.first, 24)
    try sync.close_multi_record_receiver(rx)
}
```

Each `MultiRecordSender` holds its own lease. A concurrent send can return
`Busy` until the active sender publishes all four fields. Closing the active
sender also returns `Busy`. An idle sender can still close independently.
The sole `MultiRecordReceiver` drains published records before reporting
`Closed` once all producer slots close. An unclaimed slot keeps the ring
open. See [two producers sharing a record queue](../../tests/pass/sync-channel-multi-records.crk)
for a bounded retry after both tasks join.

## Fixed-width blocks

Use `sync.block_channel(T, width, capacity, mut allocator)` to send a
fixed number of scalar values together. The width counts elements of
`T` and the capacity counts messages. Both must be positive. The channel
copies the elements, so you can reuse the input as soon as the send
returns. No slice is stored in the queue.

```crk test
import "core:sync"

test "send a whole frame" {
    mut heap = system_allocator()
    let ch = try sync.block_channel(u8, 5, 2, mut heap)
    let tx = try sync.block_sender(ch)
    let rx = try sync.block_receiver(ch)
    try sync.send_block(tx, view("hello"))
    try sync.close_block_sender(tx)
    mut frame = [5]u8 { repeat 0 }
    try sync.receive_block(rx, mut frame)
    assert_equal(frame[4], 'o')
    try sync.close_block_receiver(rx)
}
```

The `sync.BlockChannel(T)` grants one `sync.BlockSender(T)` and one
`sync.BlockReceiver(T)`. Construction, claiming and closing use `sync.Error`.
Sending and receiving use `sync.BlockError`, which includes `sync.Error`.
Both operations check for an exact slice length first and report
`WrongWidth` on mismatch. Failed receives leave the destination untouched.
The sender publishes the tail once after copying all elements. The receiver
advances the head once after copying them out. See the [parallel block
example](../../tests/pass/sync-channel-blocks.crk).

### Multiple block producers

Use `sync.multi_block_channel(T, width, capacity, senders, mut allocator)`
when several producers publish frames of the same width. All producers
share one capacity measured in complete blocks. The constructor uses
one buffer of `(capacity + 1) * width` atomic cells from the supplied
allocator and eight inline producer state words.

```crk test
import "core:sync"

test "frames from different senders drain in publication order" {
    mut backing = [512]u8 { repeat 0 }
    mut space = try arena_from_slice(mut backing)
    let ch = try sync.multi_block_channel(u8, 2, 2, 2, mut space)
    let a = try sync.multi_block_sender(ch, 0)
    let b = try sync.multi_block_sender(ch, 1)
    let rx = try sync.multi_block_receiver(ch)
    try sync.send_multi_block(a, view("AB"))
    try sync.send_multi_block(b, view("CD"))
    try sync.close_multi_block_sender(a)
    try sync.close_multi_block_sender(b)
    mut frame = [2]u8 { repeat 0 }
    try sync.receive_multi_block(rx, mut frame)
    assert_equal(frame[0], 'A')
    try sync.receive_multi_block(rx, mut frame)
    assert_equal(frame[0], 'C')
    try sync.close_multi_block_receiver(rx)
}
```

The [producer lease rules](#multiple-producers) apply to each
`MultiBlockSender(T)`. Each sender checks the width, claims its own lease
for the operation and tries the shared publication gate once. A competing
sender can get `Busy` without writing any cells. The gate holder copies
the whole frame before advancing the tail. The single `MultiBlockReceiver(T)`
drains published blocks before reporting `Closed` when all producers have
closed. As with single-sender blocks, transfers use `sync.BlockError` and
leave the destination unchanged on failure. See the [competing producers
example](../../tests/pass/sync-channel-multi-blocks.crk).

## Capacity and lifetime

The constructor allocates the backing storage.
Zero capacity and overflow of the slot count fail with `InvalidCapacity`.
An allocation failure returns `OutOfMemory`. The channel stores four atomic
`u64` control words inline. Its buffer holds one spare slot and one slot
per message. A scalar slot is one atomic cell. A block slot contains
`width` consecutive cells of that type. Overflow of `(capacity + 1) * width`
or zero width fails with `InvalidCapacity`. A record slot holds four
naturally aligned atomic cells in field order. The slot stride includes all
padding required by the most aligned cell. The allocator checks the count
against the allocation limit divided by this stride before multiplying.
Exceeding the byte limit returns `OutOfMemory`. No padding is transmitted.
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

For the single-sender APIs use one producer and one consumer. A task may take its end by `ref`.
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
