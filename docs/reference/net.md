# TCP connections

On POSIX and Windows, [crank-stream](../../tools/connected_stream/README.md)
supports `--network` on the interpreter, native, Clang Wasm and Direct Wasm.
The two Wasm backends use Node with the [hosted network imports](../../HOST-ABI.md#network-channel).
Freestanding Wasm and component builds reject `core:net` with E209.
Numeric address parsing through `core:net_address` remains portable.

For a WASI Preview 1 command, build with `--target wasm --wasi` and one
of the flags below. Use the [Wasmtime socket host](../../tools/wasi_socket/README.md)
or an embedder implementing the [descriptor contract](../../HOST-ABI.md#wasi-socket).

| Build flag | Guest call | Wasmtime host grant |
| --- | --- | --- |
| `--wasi-socket` | `net.take` | `--connect` or `--connected-fd N`, plus `--peer PEER` |
| `--wasi-requests` | `net.dial` | `--guest-dial --peer PEER` |
| `--wasi-requests` | `net.accept_once` | `--guest-listen LOCAL --peer PEER` |
| `--wasi-batch` | `net.batch` | `--guest-dial` or `--guest-listen LOCAL`, plus `--peer FIRST --also-peer NEXT` |
| `--wasi-grants` | `net.take_grants` | `--connected-fd N --peer FIRST` plus one to seven `--grant-fd FD,PEER` arguments on POSIX |

Ordinary `--wasi` builds still reject `core:net` with E209.

If a project has a permissions table, allow `network` for the library
making the calls. The launcher must still grant the connection. For a
single `net.Connection`, choose one of these calls.

| Call | `crank-stream` grant in addition to `--network` | When TCP setup happens |
| --- | --- | --- |
| `net.take(move system)` | A preconnected stream on POSIX or Windows | The host supplies the stream before the guest claims it. |
| `net.dial(move system, peer)` | `--guest-dial --peer PEER` | The launcher connects after verifying the request. |
| `net.accept_once(move system, local, peer)` | `--guest-listen LOCAL --peer PEER` | The launcher binds and listens after verifying the request. The first client must match the granted source address and port. |

A supervisor can [serve a sequence of peers](../../tools/connected_stream/README.md#accept-in-order)
on an inherited POSIX listener or a Windows shared listener. Give the
first address and port with `--peer` and the rest with `--next-peer`.
Each client gets a fresh guest process with its own `net.take` grant.
The listener stays with the host. The default and `--parallel-peers`
accept up to eight grants. `--peer-workers N` accepts up to 32 and runs
at most eight guests at once.

Each call consumes the host even on failure. For guest requests, parse
numeric endpoints with `net_address.parse_endpoint`. The launcher checks
direction, family, address bytes and nonzero port before opening a socket.
It rejects wildcard, scoped and IPv4-mapped IPv6 endpoints. Both listener
endpoints must have the same family. There is no DNS, retry or peer
authentication. See the [client and server examples](../../tools/connected_stream/guest-endpoints.md).

Missing or mismatched grants and OS permission denial give `ConnectionNotGranted`.
The socket attempt has its own `--timeout` budget. Expiry gives `TimedOut`
and other socket setup failures give `ConnectionOpenFailed`. The control pipes can
also report transfer errors. Failed guest setup makes `crank-stream` exit
with status 1 even if the program handles the error. The Wasmtime socket
host returns the guest exit code when the guest handles an error.

## Ordered batches

For repeated connections to one peer, see [Reconnecting a TCP client](tcp-client.md).

[One guest on POSIX or Windows](../../tools/connected_stream/README.md#several-connections-in-one-guest)
and a WASI Preview 1 command built with `--wasi-batch` can claim an ordered
batch of two to eight grants using
`net.batch(move system) -> Error!Batch`. Both launchers take `--peer FIRST`
and one to seven `--also-peer PEER` arguments with either `--guest-dial`
or `--guest-listen LOCAL`. Parse guest endpoints with `core:net_address`.
With `crank-stream`, also pass `--network`.

| Operation | Behavior |
| --- | --- |
| `net.dial_next(mut group, peer)` | Dial the next granted endpoint. |
| `net.accept_next(mut group, local, peer)` | Accept the next peer through the same launcher-owned listener. |
| `net.receive(mut group, mut into)` | Read up to 65,535 bytes. Zero for a nonempty slice means EOF. |
| `net.send(mut group, data)` | Send up to 65,535 bytes. Return the number accepted by the TCP socket. |
| `net.disconnect(mut group)` | Close the current socket. The next grant is then available. |
| `net.discard_batch(move group)` | Consume the batch and release its channel. Unused grants expire. |

`crank-stream` exits with status 1 if the guest releases a batch before
requesting its first endpoint. The WASI runner returns the guest exit code.
The guest may leave later slots unused.

Opening and disconnecting return `Error!void`. Transfers return `Error!usize`
and can be short. Loop on the unprocessed suffix. An empty slice returns
zero locally. One socket can be active at a time. Every request must match
the next slot exactly. A request out of order or a socket failure terminates
the batch. A failed transfer can have visible effects. Never resend it
automatically. Use `defer net.discard_batch(move group)` immediately after
the claim to cover early exits. The session deadline bounds connection
setup and all transfers. The WASI runner checks it at each command.

## Transfers

Use `net.read` and `net.write` for one transfer of up to 65,536 bytes.
Use the following helpers for a fixed-size frame. They loop over short
transfers without allocating or reading beyond the supplied slice.

| Operation | Success | Failure |
| --- | --- | --- |
| `net.read_exact(mut conn, mut into, mut received)` | Fills the mutable byte slice | `net.Error.UnexpectedEof` if the stream ends early, or `net.Error.ConnectionReadFailed` |
| `net.write_all(mut conn, data, mut sent)` | Writes the byte slice to the host channel | `net.Error.ConnectionWriteFailed` if a write fails or makes no progress |

Both calls return `net.Error!void` and reset the caller's mutable `usize`
counter to zero before the first transfer. An empty slice succeeds without
touching the stream. On error, `into[0..received]` contains the bytes read
and the rest of the slice is unchanged. For a failed write, the host
accepted `data[0..sent]`. Resending that prefix can duplicate bytes.
Host acceptance does not guarantee delivery to the peer.

Both helpers borrow the connection exclusively. They can block while the
host waits for the peer. The caller must still consume the connection with
`net.close(move conn)` or `net.discard(move conn)` on every path. See the
[four-byte echo fixture](../../tests/fixtures/stream-net-exact.crk) for an
example that closes the connection after either success or failure.

## Full-duplex transfers

Use `net.split(move connection)` when separate tasks need to read and write
a single connection. The resulting `net.Duplex` contains a `net.Reader` and
a `net.Writer`. Destructure the pair into separate bindings before lending
them to tasks.

```crk
let halves = net.split(move connection)
let net.Duplex { reader: input, writer: output } = move halves
mut reader = move input
mut writer = move output
// net.read_half(mut reader, mut into)
// net.write_half(mut writer, data)
let connection = net.reunite(move reader, move writer)
```

The half operations transfer once, with the same byte count and error
rules as `net.read` and `net.write`. Join the tasks before reuniting the
halves. Reunion performs no I/O and gives back the connection for further
transfers or close. Hosts without parallel network scheduling can still
use the half operations in serial order.

## Cancellation and deadlines

Pass a `task.Cancel` as the last argument to these helpers.

| Call | Counter on cancellation |
| --- | --- |
| `net.read_exact_cancellable(mut conn, mut into, mut received, cancel)` | Bytes already read into the start of `into` |
| `net.write_all_cancellable(mut conn, data, mut sent, cancel)` | Bytes already accepted by the host |
| `net.read_exact_half_cancellable(mut reader, mut into, mut received, cancel)` | Bytes already read into the start of `into` |
| `net.write_all_half_cancellable(mut writer, data, mut sent, cancel)` | Bytes already accepted by the host |

All return `net.TransferError!void`, which includes `net.Error` and
`task.Error`. Each resets the counter to zero and runs `task.check(cancel)`
before every nonempty host transfer. A cancelled token or expired deadline
prevents the next call. An empty slice succeeds even with a cancelled token.

Pass `--network --clock` when using `crank-stream`. Arm a scope with
`time.cancel_after(group, clock, duration)` using a monotonic clock
obtained before moving the host. A live deadline bounds waits for input
or output capacity, even if the peer stalls after a short transfer. Each
retry uses the original deadline. `DeadlineExceeded` leaves the connection
open and the count valid. A completed transfer still counts if the clock
passes the deadline during the call. A copied token cannot observe a
later `task.request_cancel` in another task.

| Launcher or adapter | Live monotonic deadline |
| --- | --- |
| POSIX `crank-stream` | All four engines bound the wait. |
| Windows `crank-stream` | All four engines bound the wait. |
| WASI Preview 1 socket | Both Wasm backends bound the wait with the Wasmtime socket runner or a host that supports socket polling and nonblocking transfers. |

See the [stalled frame fixture](../../tests/fixtures/stream-net-wait.crk)
for a timed read followed by a retry on the same stream. The wait covers
the guest channel. Bytes accepted by that channel may still be in the
relay when the deadline expires. Keep the launcher's session timeout for
connection setup, relay shutdown and operations without a live deadline.

The [mixed task fixture](../../tests/fixtures/stream-net-tasks.crk) uses
`--network --clock --scratch-files` on Linux. In a sequential `fail_fast` scope,
a failed file task suppresses the following socket write. On the success
path the guest stages a file before reading and joins the read before
lending the same connection to the write task.

## Interrupting a stalled transfer

Create a one-shot `net.CancelSignal` with `net.cancel_signal()` and share it
by reference. A sibling task can call `net.request_cancel(ref signal)`.
The signal stays set for the rest of its lifetime. It carries no payload.

| Call | Counter on cancellation |
| --- | --- |
| `net.read_exact_interruptible(mut conn, mut into, mut received, ref signal, clock)` | Bytes already read into the start of `into` |
| `net.write_all_interruptible(mut conn, data, mut sent, ref signal, clock)` | Bytes already accepted by the host |
| `net.read_exact_half_interruptible(mut reader, mut into, mut received, ref signal, clock)` | Bytes already read into the start of `into` |
| `net.write_all_half_interruptible(mut writer, data, mut sent, ref signal, clock)` | Bytes already accepted by the host |

Obtain `clock` with `time.monotonic(host)` before consuming the host and grant
`--network --clock`. These helpers reset the counter to zero and complete
empty slices immediately. Each bounds the next host wait with a fresh
10 ms deadline and checks the signal before retrying or transferring more
bytes. Cancellation returns `net.TransferError.Cancelled` with the connection
still open. An operation that finishes before observing the signal succeeds.
Actual wake-up time depends on the adapter and scheduling. Use an adapter
that supports live monotonic deadlines, as listed above. The connection
or half and its byte counter remain exclusive to the transfer task.

Native mixed groups accept one transfer per split direction, including
the cancellable and interruptible forms. For a live deadline in such a
group, arm a separate scope and pass its token as a named binding. The
absolute deadline stays in effect in the mixed scope. The
[duplex wait fixture](../../tests/fixtures/stream-net-duplex-wait.crk) also
shows a shared signal set by a sibling and how to resume on the same connection.

## Independent native grants

For a service that accepts clients nobody named before, see [the listener](listener.md):
its `accept` gives the `net.GrantedConnection` of this section.

Both [Node Wasm worker backends](wasm-workers.md#independent-tcp-grants)
also accept these grant tables with `--workers N`. They keep the sockets
in the launcher and use the same claim, readiness and transfer API.

On Linux and macOS, `crank-stream --backend native --network --fd FD --peer PEER`
accepts up to seven additional `--grant-fd FD,PEER` arguments. Each descriptor
must identify a distinct connected TCP socket. The launcher checks every
numeric peer against its socket before starting the guest. The table contains
the primary socket at slot 0 and the additional sockets in argument order.

On Windows, use `--shared-socket blocking` or `--shared-socket nonblocking`
with `--peer PEER` and up to seven additional `--grant-shared PEER` flags.
Send one `socket.share(launcher_pid)` record per socket on the launcher's
stdin and close the pipe. Prefix each record with its two-byte little-endian
length. All grants use the supplied original socket mode. The launcher
checks each connected socket, duplicates it into the guest, and restores
the original mode when the guest exits. Windows readiness notifications
wake the suspended wait through an I/O completion port.

`net.take_grants(move host)` consumes the host capability.
`net.take_grants_and_output(move host)` consumes it and returns `grants`,
`stdout` and `stderr` so the guest can write body bytes and diagnostics through
`io.write_stream`.
`net.claim_grant(mut grants, slot)` yields one affine
`net.GrantedConnection` or `net.Error.ConnectionNotGranted`. Each slot can be claimed
once, even after `net.close_grant(move conn)` retires it. Use
`defer net.discard_grant(move conn)` for early exits.

`net.try_read_grant(mut conn, mut into)` and
`net.try_write_grant(mut conn, data)` attempt one transfer. They return
`net.ReadyError.WouldBlock` without accepting bytes if the socket cannot
progress. A short successful write accepts only the reported prefix. A zero
read of a nonempty slice signals EOF. A caller can retain byte offsets in
its own storage and retry only pending operations.

`net.wait_grants(mut grants, interests, timeout_ms)` accepts a
`net.GrantReady` with `readable` and `writable` masks. Bit `n` names slot
`n`. The return masks report which of the requested directions had events.
Peer closure or a socket error can produce an event, so the subsequent
transfer determines the outcome. A zero timeout probes readiness, and
timeout or an interrupted wait returns empty masks. Nonempty masks must
refer to live, claimed slots.

`net.wait_grants_interruptible(mut grants, interests, ref signal, clock, span)`
uses one monotonic budget and checks the shared cancellation signal between
host waits of at most 10 ms. It reports `Cancelled` or `DeadlineExceeded`
without consuming bytes or closing a socket. When both are observed,
cancellation takes precedence. Obtain `clock` from the host before taking
the grant table and launch with `--clock`.

On Linux, macOS and Windows, `--parallel-io --threads 2` also admits adjacent direct spawns
in supported native `join_all` scopes. A group can combine one interruptible
readiness wait, nonblocking grant transfers on exclusive connection loans,
and independent compute tasks. The readiness wait can cover several live
sockets together while the other execution slot does ready work. The native
wait holds one execution slot. Ordinary blocking transfers
do not use the grant table. Other backends return `ConnectionNotGranted` when
claiming a slot.

### Suspended grant transfers

`net.read_grant_suspending(mut conn, mut into, ref signal, clock, deadline)`
and `net.write_grant_suspending(mut conn, data, ref signal, clock, deadline)`
wait for one successful transfer and return its byte count as a `usize`.
A short transfer completes the call. A zero read on a nonempty destination
means EOF. Empty buffers return zero immediately. Pass an absolute
`time.Instant` and a monotonic clock. Cancellation and expiry are checked
before each nonempty attempt. The [short transfer example](../../tests/fixtures/stream-native-grants-short.crk)
runs a ready write alongside two waiting reads on two execution slots.

`net.read_exact_grant_suspending(mut conn, mut into, mut received, ref signal, clock, deadline)`
and `net.write_all_grant_suspending(mut conn, data, mut sent, ref signal, clock, deadline)`
accept an absolute `time.Instant`. Initialize the count to zero for a fresh
operation or pass the count from a previous attempt on the same connection
and buffer. A resumed transfer starts at that offset. A cancellation or
deadline leaves the count at the number of bytes accepted so far and the
connection open. A completed transfer succeeds. Cancellation takes precedence
if a retry observes both cancellation and expiry.

In a supported native Linux, macOS or Windows `join_all` scope with
`--parallel-io --threads N`, these operations perform a single nonblocking
transfer per runnable step. An unfinished step records its readiness
interest and releases the execution slot. The coordinator waits for the
combined interests after runnable work completes and retries parked steps
with their original signals and deadlines. The task scope supplies bounded
frames, and each transfer borrows caller-owned buffers and counters until
join. The dispatcher allocates no heap storage.

Use adjacent spawns with disjoint connection and mutable buffer loans.
Direct calls and transparent forwarding helpers can use compact step
frames. For [general I/O functions](../design/threads-and-task-io.md#user-defined-io-tasks)
the native scheduler saves the call stack at the wait. Multiple calls,
loop bodies, side effects before the wait and deferred cleanup execute
exactly as in a single invocation. A group can also contain independent
nonblocking grant operations, file tasks and eligible compute spawns.
The [full-output example](../../tests/fixtures/stream-native-grants-suspend.crk)
cancels a stalled write from a different task and resumes at its committed
prefix. Outside an admitted group each call uses the calling execution slot
for its bounded waits.

## Temporary files with the stream relay

On Linux, [file tasks on a TCP stream](../../tools/connected_stream/README.md#file-tasks-on-a-tcp-stream)
shows a sequential task scope combining file operations and relayed
`core:io` reads and writes on all four backends. Pass `--scratch-files`
for a fresh per-session directory. The example uses the standard stream
relay on all four backends.
