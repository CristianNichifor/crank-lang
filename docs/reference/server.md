# A server: thousands of clients in one loop

`core:server` manages connections on one thread. The launcher binds and
listens. The program takes clients from the open listener and sets their
deadlines. The server allocates its connection table once at startup.

Native Linux uses `epoll`. The [native macOS trial](../design/macos-server-decision.md)
uses `kqueue` with the same API and launcher flags. The [loopback trials](../design/macos-server-decision.md#capacity-follow-up)
reached 10,000 occupied slots on each tested host. The [HTTP service](../../applications/http_service/README.md)
uses the Linux server. For up to eight clients, [core:listener](listener.md)
is simpler.

On Linux you can request a table of up to 1,000,000 places. Each open
connection needs a file descriptor, kernel socket memory and application
state. Use the [staged loopback trial](../guides/ci.md#large-linux-connection-trial)
to check how many places a particular runner can occupy. A per-address
limit below the table size currently requires a linear scan on admission.
The trial uses a table-wide limit and an echo fixture with small fixed
buffers. The HTTP example has different costs.

The [hosted quota experiment](../guides/ci.md#compare-per-address-http-admission)
builds a separate runtime with an address index. Ordinary programs keep
the scan. For a lower address limit the experiment adds
`16 × ceil(3 × places / 2)` bytes to the caller's table. At one million
places the table then occupies 56,004,160 bytes before the separate
deadline and slot buffers. A table-wide limit adds zero bytes.
Each bucket holds the IPv4 address or leading 64 IPv6 bits and a live
count. The index uses linear probing and closes gaps on final removal.
Collisions can still require linear work. New peers consume a count only
after the OS accept and range checks succeed. A dropped peer releases
its count before its place can be reused or retired.

At 8,192 places, the [address index trial](../guides/ci.md#address-index-results-on-linux)
finished filling and verifying connections sooner in two of four pairs
and used 214 KiB more RSS at the median. The index remains experimental.
A [separate HTTP trial](../guides/ci.md#reader-results-at-100000-connections)
verified 100,000 open sockets with up to 1,024 active readers. The driver
missed 2,872 scheduled sends at that load. The service's maximum sustained
rate remains unknown.

Save the example below as `echo.crk` and start it on loopback.

```sh
./crank-stream --listen 127.0.0.1:8080 --accept-from 127.0.0.0/8 --max-connections 16 \
    --clock echo.crk
```

## An echo server

```crk
import "base:mem"
import "core:server"

error Failure { include server.Error, Done = "the client is finished" }

// What a client has not taken yet: rest[sent..]. An idle client holds no block of memory.
type Client { rest: Buffer(u8), sent: usize }

fn nothing(heap: mut Allocator) -> mem.Error!Client {
    return Client { rest: try buffer.reserve(u8, mut heap, 0), sent: 0 }
}

// One step for one client. An error ends this client, never the service.
fn step(door: mut server.Server, client: mut Client, event: server.Event, block: mut []u8, now: time.Instant) -> Failure!void {
    if event.expired { fail Failure.Done }
    mut heap = system_allocator()
    if client.sent < client.rest.len {
        client.sent += try server.write(mut door, event.peer, client.rest[client.sent..])
        if client.sent < client.rest.len { return }
        client.rest = try buffer.reserve(u8, mut heap, 0)
        client.sent = 0
        server.watch(mut door, event.peer, true, false)
    } else {
        let count = try server.read(mut door, event.peer, mut block)
        if count == 0 { fail Failure.Done }
        let sent = try server.write(mut door, event.peer, block[0..count])
        if sent < count {
            // Back pressure: read nothing more from this client until it has taken the rest.
            client.rest = try clone(mut heap, block[sent..count])
            server.watch(mut door, event.peer, false, true)
        }
    }
    server.deadline(mut door, event.peer, now + time.from_seconds(30))
}

fn serve(door: mut server.Server, clock: time.Clock) -> Failure!void {
    mut heap = system_allocator()
    mut clients = try buffer.reserve(Client, mut heap, server.capacity(door))
    for i in 0..server.capacity(door) { try buffer.push(mut clients, try nothing(mut heap)) }
    mut block = try buffer.fill(mut heap, 65536, 0 as u8)
    let none = server.nobody()
    mut events = [64]server.Event { repeat none }
    mut stopping = false
    while !stopping or server.count(door) > 0 {
        let turn = try server.wait(mut door, clock, mut events, time.from_seconds(60))
        let now = time.now(clock)
        for event in events[0..turn.count] {
            let at = server.place(event.peer)
            step(mut door, mut clients[at], event, mut block, now) catch |why| {
                if why == Failure.NotReady { continue }
                server.drop(mut door, event.peer)
                let old = buffer.replace(mut clients, at, try nothing(mut heap))
            }
        }
        if turn.incoming {
            for i in 0..64 {
                let peer = server.accept(mut door) catch { break }
                server.watch(mut door, peer, true, false)
                server.deadline(mut door, peer, now + time.from_seconds(30))
            }
        }
        if turn.stopping and !stopping {
            stopping = true
            server.end_all_by(mut door, now + time.from_seconds(5))
        }
    }
}

fn main(system: Host) -> i32 {
    mut heap = system_allocator()
    let clock = time.monotonic(system)
    mut door = server.open(move system, mut heap) catch { return 3 }
    defer server.close(move door)
    serve(mut door, clock) catch { return 4 }
    return 0
}
```

A program has one server, because `open` uses up the `Host`. Take what else the program needs of it
before: `time.monotonic(system)`, `os.args(system, ..)`, a folder of `system.files`.

## The calls

| Call | Result |
| --- | --- |
| `server.open(move system, mut allocator) -> Error!Server` | takes the listener and allocates the table. The server must be closed (E331). `NoGrant`, `NoBackend`, `OutOfMemory` |
| `server.wait(mut door, clock, mut events, limit) -> Error!Turn` | waits for at most `limit`; see below |
| `server.accept(mut door) -> Error!Peer` | takes one client and never waits. `NotReady`: nobody is there. `Full`: no place or no descriptor is free. `Stopping` |
| `server.read(mut door, peer, mut into) -> Error!usize` | one read of at most 64 KiB; 0 on a nonempty slice means that the client ended its side. `NotReady` |
| `server.write(mut door, peer, data) -> Error!usize` | one write of a prefix; 0 means that the client takes nothing now |
| `server.finish(mut door, peer) -> Error!void` | ends our side after all that was written; the client can still send |
| `server.drop(mut door, peer)` | closes the connection and frees its place |
| `server.watch(mut door, peer, reads, writes)` | what `wait` looks at for this peer, until the next `watch` |
| `server.deadline(mut door, peer, instant)` | the peer is reported as `expired` from then on, in place of its deadline before |
| `server.end_all_by(mut door, instant)` | no deadline is later than this, also of peers without one and of new ones |
| `server.address(door, peer) -> Error!net_address.Address` | the address of the client |
| `server.capacity(door)`, `server.count(door)` | the places, and the connections that are open |
| `server.place(peer) -> usize` | the index of the peer below `capacity`, for a table of the program |
| `server.nobody() -> Event` | an event of no connection, to fill a list with |
| `server.close(move door)` | closes the door and every connection |

`wait` gives a `Turn { count, incoming, stopping }`:

- `events[0..count]` are `Event { peer, readable, writable, expired }`, each peer at most once. A turn reports at
  most 256 ready peers and 128 expired ones; the list must not be empty.
- Expired peers come first and fill at most half of the list. A peer that is ready or expired and is left alone is
  reported again by the next `wait`, so drop an expired peer or give it another deadline.
- When more peers are ready than the list holds, the system goes round among them. Nobody is left out.
- `incoming`: a client is at the door. Take a limited number, such as 64, so that others get their turn.
- A client that closed or failed is reported as ready for what is watched; the next read or write says what happened. A peer that
  is watched for nothing is only reported when its deadline passes.
- `wait` never sleeps past the first deadline. It may come back early with nothing.

After `accept` nothing is watched and there is no deadline. Set both. Set the deadline when a *request* begins and do not
move it for each byte: that ends a client that sends one byte a second.

## Back pressure

Watch a client that does not take its answers for writing only. Its bytes then stay in the kernel, and its sending stops. While every place
is taken `wait` does not look at the door: clients wait in the queue of the system, and the loop sleeps. The same
holds when the process has no descriptor left; then the loop looks again ten times a second and at each `drop`, whatever else the program calls.
When the system cannot watch the door at all, `open` gives `WaitFailed`.

## Names

A `Peer` is a small value that can be copied. It gives no access without the server, and cannot be made
outside `core:server` (E206). After `drop` its name is dead: `read`, `write`, `finish` and `address` give `PeerGone`, and `drop`, `watch` and
`deadline` do nothing. This also holds for an event later in the same list, and when the place has a new client. A name never
comes back.

An index of `place` does belong to the next client after a `drop`. So take new clients after the list of events, as
the example does, or a program that drops *other* peers in the middle of a list must look whether an event is still
about the client in its own table.

The runtime checks this, not the library: the sockets are in the table, but only `runtime/c/c_server_runtime.h` reads one. Each call hands it the
table and the whole name. It compares the name with the place, and the table with the address where it was made. A mistake in
`core/server.crk` therefore gives `PeerGone` or `Lost`, not the socket of another client.

## Memory

`open` allocates 52 bytes for each place and 4.2 KiB, and nothing is allocated later. `--memory-limit`
counts it. On Linux the kernel takes about 2.9 KB more for an idle connection. What the program keeps for a client is its own business: the example
keeps no block for an idle one. With 5,000 clients, limit what all of them hold together, not only each.

## Stopping

SIGTERM and SIGINT end a `wait`, and it says `stopping` from then on. The door is closed: clients that nobody accepted yet are
refused, and `accept` gives `Stopping`. The program finishes what it has, best with `end_all_by`, and ends. A second
signal changes nothing, at any time. A signal to the launcher is passed on; after `--stop-timeout` (10 seconds unless given) it kills the program. Before
`open` and after `close` a signal ends the program at once, as usual.

## The grant

The flags are those of [core:listener](listener.md#the-grant), with these differences:

| Flag | Meaning |
| --- | --- |
| `--max-connections N` | Request 1 to 1,000,000 table places on Linux or 1 to 10,000 on experimental macOS. The launcher needs a descriptor limit of at least N + 64 on Linux or N + 66 on macOS and raises the soft limit if necessary. The table size alone gives no guarantee of host capacity. |
| `--max-per-address N` | connections of one address at once, where an IPv6 /64 counts as one address. Required when a range goes beyond loopback. Behind a proxy all clients have its address: give the number of connections |
| `--stop-timeout SECONDS` | from the signal to the kill; 10 without it |
| `--timeout SECONDS` | the program is asked to stop after this long, with the same time to do it; the status is 1 |

- The launcher requests a listen backlog of at least 128 and otherwise the
  configured number of places. The host can cap this value. On Linux the
  cap is `net.core.somaxconn`.
- On Linux the kernel holds about 64 KiB of unread bytes for a client.
- What is beyond `--max-per-address` is closed before a byte is read, like a peer outside the ranges. The runtime counts the places
  when a client comes, which on Linux takes about 8 instructions for each place, and only with a limit below `--max-connections`.
- Someone with an IPv6 /56 or /48 has many /64 networks. The limit slows them down and does not stop them.

A program uses `core:listener` or `core:server`, not both; the launcher refuses it. A [permissions] table must give the code that uses the server
`listen` and `clock`, which `open` needs already, and `network` for `read`, `write` and `address`. Without one of them it is E410. No call of the library or the runtime opens a socket, binds, listens or connects.

## Backends and systems

| Where | `server.open` |
| --- | --- |
| native on Linux, started by `crank-stream --listen` | the server |
| native on macOS, started by `crank-stream --listen` | experimental server (S3) |
| native on Linux or macOS without a launcher grant | `NoGrant` |
| native on Windows | `NoBackend`; `crank-stream --listen` refuses the program there |
| interpreter, Clang Wasm, Direct Wasm | `NoBackend`; `crank-stream --listen` refuses these backends |
| WASI, components, freestanding Wasm | E209 at the import |
| native with connections fixed at the build or with task I/O under `--parallel-io` | `NoBackend` |

A program that does not import `core:server` has the same generated code as before on every backend.

Run the tests with `python3 -m unittest tests.test_server`. On Linux,
`CRANK_NIGHTLY=1` adds the case with 5,000 clients.

The shared native server contract is available with
`python3 -m unittest tests.test_server.ServerContract`. It checks deadline expiry, wakeups from
connections, client data and stop signals, draining pending responses during stop, and slot reuse
after EOF or reset. It also checks that stale peer names cannot affect a replacement connection
and that a one-entry event list makes progress. Run the contract on
Linux and macOS with Clang. Every case must execute on each host to
establish parity. Descriptor and memory measurements that use `/proc`
or `prlimit` stay in the Linux tests. Windows support is a separate decision.
