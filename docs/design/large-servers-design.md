# Servers with thousands of connections

Status: partly built.

- Built: slice S1, `core:server` on Linux with `--stop-timeout` ([reference](../reference/server.md)), and slice S2, the
  [HTTP service](../../applications/http_service/README.md) on it with `--max-per-address`. The [S3 trial](macos-server-decision.md)
  adds native macOS readiness with `kqueue`. The [S5 trial](#windows-readiness-decision)
  uses `WSAPoll` on native Windows. Section 13 describes the Linux measurements.
- Not built: S4, scalable Windows readiness, S6 to S9 and removal of `keep`, `watch` and `wait` from `core:listener`. `--processes`,
  `sync.change` and waiting channels do not exist.

**Recommendation.** Add one module, `core:server`: one loop on one thread that holds up to 10,000 connections through the system's
readiness queue (epoll first), with a deadline for each connection and memory that the program passes in. The launcher still binds and
grants. For several cores, start several such processes on one listening socket; that needs no change to the language. Shared data stays
with the loop that owns it. Tasks and a lock come later, because today's scheduler cannot run them beside a loop (section 2). Existing
programs keep their generated code, because `core:net` and `core:listener` are not touched.

Labels: **measured** is a run on 2026-12-25 on base e8d952d63 (Linux 6.8, x86-64, loopback, load average about 50, so times are rough and
only large ratios count); **read** names its source; **estimated** was not run.

## 1. One thread, from 8 to thousands

### What limits it today

- `core:listener` has 8 places because `wait` packs its interests into one `i32`, as `core:net` does. A ninth place is refused at launch.
- With 8 silent clients on the [HTTP service](../../applications/http_service/README.md), a ninth got its answer after 27 s, when the
  first idle limit of 30 s ended (measured). Eight strangers stop the service.
- The service's own loop looks at every client in every turn. Three of its scans cost 155,000 instructions a turn for 5,000 idle sessions
  (measured).

### Readiness

Processor time to wait, find the one ready connection and read a byte (measured, C, 3,000 interleaved turns a run; medians of three runs,
lowest turn in brackets):

| Connections | `poll` | `epoll` |
| ---: | ---: | ---: |
| 8 (one run) | 10 µs (3) | 9 µs (3) |
| 1,000 | 221 to 234 µs (31) | 5 µs (3) |
| 5,000 | 3,096 to 3,562 µs (1,311) | 7 to 8 µs (4) |

`poll` is right for 8 and wrong for 5,000. The queue of each system:

| System | Mechanism | Note |
| --- | --- | --- |
| Linux, first | `epoll`, level-triggered | goes round the ready connections when the list is short (read: epoll_wait(2); measured: 5,000 ready, a list of 50, each reported once in 100 calls) |
| macOS, second | `kqueue`, level-triggered | [S3 trial and loopback measurements](macos-server-decision.md#capacity-follow-up) |
| Windows, third | `WSAPoll` | [S5 decision](#windows-readiness-decision), opt-in only, up to 512 places |

Level-triggered, because edge-triggered turns one forgotten read into a client that hangs for ever. Interest changes only when a client
stops or starts taking its answers, so an ordinary request costs no extra call.

### The table and its memory

`server.open` allocates the whole table once, from the allocator it is given. `--memory-limit` counts it. A place holds the socket, a
turn, the deadline, the interests and the address. A `Peer` is one `u64`: 16 bits of place and 48 bits of turn. The same number tags the
event in the system's queue, so a late event for a closed place is recognised.

| For one idle client | Bytes | |
| --- | ---: | --- |
| Kernel: socket and epoll entry | 2,900 | measured in a cgroup, half of both loopback ends; grows with unread data |
| `core:server` table | about 64 | estimated |
| Session of the HTTP service | 1,370 | measured, 10,000 against 1,000 sessions |
| TLS session, OpenSSL 3.0 | 17,200 | measured through Python's `ssl`, its small objects included |

So 5,000 idle clients take about 22 MB, and with TLS 108 MB (calculated). Busy ones are the danger: 5,000 clients that each send 8 KiB of
head and 64 KiB of body, today's limits of the service, hold 369 MB (calculated). A server needs one budget for all unfinished requests,
not only a limit for each.

### Fairness, back pressure, deadlines

- **Fairness.** One event gives one read of at most 64 KiB. The example takes 64 events and 64 new clients a turn. Expired peers come
  first, but fill at most half of the list.
- **Back pressure.** A client that does not take its answers is watched for writing only; its sending stops in TCP. `write` returns 0 when
  nothing fits. While the table is full, or the process has no descriptor left, the door is not watched: clients wait in the system's
  queue and the loop does not spin.
- **Deadlines.** `server.deadline` sets one instant for each peer. A heap inside the table finds the first one; setting costs log N, not
  N. `wait` never sleeps past it and reports the peer as `expired`. A program sets it when a *request* starts and does not move it for
  each byte: that is what ends a client that sends one byte a second.
- **Stop.** Linux and macOS wake the loop on SIGTERM or SIGINT. Windows checks a stop event
  or a console stop request between polls. Once `wait` says `stopping`, the server stops accepting.
  `end_all_by` caps all deadlines, also later ones. After `--stop-timeout` (10 s) the launcher kills the program.

### The calls

```text
open(system: Host, space: mut Allocator) -> Error!Server      // must be closed (E331)
capacity(ref door), count(ref door) -> usize                  // places; open connections
wait(mut door, clock, mut []Event, limit) -> Error!Turn       // Turn { count, incoming, stopping }
accept(mut door) -> Error!Peer                                // never waits: NotReady, Full, Stopping
read(mut door, peer, mut []u8) -> Error!usize                 // 0: the client ended its side; NotReady
write(mut door, peer, []u8) -> Error!usize                    // 0: the client takes nothing now
finish(mut door, peer) -> Error!void                          // end our side, go on reading
drop(mut door, peer)                                          // close; an old name does nothing
watch(mut door, peer, reads, writes)
deadline(mut door, peer, time.Instant)
end_all_by(mut door, time.Instant)
address(ref door, peer) -> Error!net_address.Address
place(peer) -> usize                                          // index for the program's own table
nobody() -> Event
close(door: Server)                                           // closes everything it still has
```

`Event` is `{ peer, readable, writable, expired }`. `Error` includes `mem.Error` and adds `NoGrant`, `NoBackend`, `WaitFailed`,
`NotReady`, `Full`, `Stopping`, `PeerGone` and `Lost`.

### A complete server

This echo server is [tests/fixtures/server/echo.crk](../../tests/fixtures/server/echo.crk). It was written before the module, against a stub, and runs unchanged.

```text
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

## 2. Several cores

| | One process per core | One loop, work handed to tasks | One loop per thread |
| --- | --- | --- | --- |
| Shared data | none; a file or a database | the loop owns it | needs section 3 |
| After a trap | one process ends, with its clients | everything ends | everything ends |
| Language needs | **nothing** | pool tasks beside a host task; channels that wait and carry owned bytes; a way for a task to wake `wait` | the same rule for host tasks; a `Server` that splits into parts a task may own; a lock |

**Why tasks do not work today** (measured, native, `--threads 4`): a task that uses the host runs on the caller, and it runs *before* the
pool tasks start. A feeder task filled a channel of 4 messages and waited in vain for its worker; the worker ran only after the feeder
gave up. A loop in the body of the scope is no better: a single spawn before it ran to its end first. `crank effects` says so in both
cases. Workers beside an endless loop would never start.

### S4 shared-port trial

**Proposed, pending the decision in section 12.** Start with a Linux-only,
opt-in experiment for stateless services. Keep the existing single-process
[server contract](../reference/server.md) as the default. Several processes
inherit one listening socket. The kernel chooses among waiting acceptors.
There is one pending queue and no transfer of established connections.
Measure skew before considering separate sockets with `SO_REUSEPORT`.
No change to Crank source syntax or task scheduling is needed.

**1. Divide the grant before binding.** In
[`_listen.py`](../../tools/connected_stream/_listen.py), validate the existing
endpoint and client ranges once. For N workers and C total places require
1 ≤ N ≤ C. Use `q, r = divmod(C, N)`. Give the first r workers q + 1 places
and each remaining worker q places. Pass that local size to `grant_text`.
Each worker needs the [Linux descriptor allowance](../reference/server.md#the-grant)
for its own table. Reject a per-address limit smaller than C in this
trial. Independent counters could admit too many clients, and fixed
subquotas could refuse clients while another worker has spare capacity.
Preserve the requirement for an explicit limit beyond loopback.

Each worker owns one `Server`, readiness queue, clock, deadline heap,
peer names and application state. Key diagnostics by worker and peer.
The same place and turn can appear in another process. Budget about
52 × C bytes across all tables plus 4.2 KiB per worker, then account
separately for kernel sockets, runtime and application memory. A
per-process memory limit applies N times. Report the total allowed
bytes and the actual RSS of each worker.

**2. Establish readiness and stop as a group.** Bind once with
`bound_listener`, launch the same built program N times through `start`,
then close the launcher's copy. Give each child a private startup pipe.
Report ready only after every `server.open` confirms queue registration.
Close startup pipes after acknowledgement. On a partial spawn, failed
open, early exit or startup timeout, close remaining launcher descriptors,
signal all surviving workers, kill stragglers and reap every child.
Fail the group on unexpected worker exit. Defer automatic restarts until
there is a policy for lost clients and replacement capacity.

In [the native runtime](../../runtime/c/c_server_runtime.h), request
`EPOLLEXCLUSIVE` only when adding the shared listener, including rearming
after `uni_serve_guard` removes it. Leave peer watches and signal pipes
unchanged. A full worker pauses its own watch. A worker losing an accept
race returns to its loop on `NotReady`. Keep bounded accepts per turn.
A stopping worker removes its watch and closes only its copy of the
listener. Group admission ends once all copies close. On launcher stop
or timeout, signal all workers before waiting, using one absolute
`--stop-timeout` deadline for the group. Repeated signals cannot extend it.
Keep timeout status 1. Leave experimental macOS and Windows outside this
trial until their readiness and shutdown behavior is tested separately.

**3. Prove correctness before reporting speed.** Extend the
[echo fixture](../../tests/fixtures/server/scale.crk) with worker-tagged
receipts. Test uneven division (ten places across three workers), full
tables, a paused worker, concurrent accepts, slot reuse, idle expiry,
a worker exit during a partial write and stop during startup. Check
per-worker and total occupancy, progress for existing peers, no stale
delivery, all children reaped and port reuse after shutdown.

For HTTP, reuse the [service](../../applications/http_service/README.md)
parser and session loop in a separate read-only fixture with identical
in-memory items in every worker. Reject mutations and give it no file
grant. The existing `items/items.kv` has one writer. Keep its PUT, drain
and restart checks in the original service trial. Split the 32 MiB
[waiting budget](../../applications/http_service/limits.crk) across workers
and keep the same aggregate cap in the one-worker control.

Compare one, two and four workers on the same host and port in alternating
paired order. Reuse the [reader schedule](../guides/ci.md#more-active-readers-at-fixed-http-occupancy)
at 100,000 total sockets and 64, 256 and 1,024 readers. Verify every
response, occupancy between windows and clean drain. Record accepts and
active readers per worker, reply rate, p95 and p99 latency, CPU, RSS and
missed sends by cause. Label independent ports as a different workload.
Equal paced reply counts establish delivery at that load. Claim higher capacity only
when a higher offered rate is sustained in both run orders at the same
latency limit with driver headroom, correct responses and unchanged total
budgets. Otherwise publish the measurements and leave scaling open.

## 3. Changing data from several tasks

Small programs, run or checked on this base:

| Program | Result today |
| --- | --- |
| Two tasks get `mut` of one map | refused: E172 "Cannot use m while task a has it" |
| Two tasks add 100,000 each to one `AtomicCell` by `ref` | runs, 200,000 every time |
| Two tasks, each with a map of its own | runs |
| One task owns the map, two send it numbers through a bounded channel | runs, but the owner must spin: `receive` answers `Empty` at once |
| A channel of `Buffer(u8)` | refused: E223, only numbers, four-field records and fixed blocks |
| A lock written by hand: an atomic flag beside a value, by `ref` | refused: E110, the value cannot change |
| A guard record for any `T` with a `ref` to its lock | refused: E172, only a record that is not generic can hold a reference |
| A function type with a `mut` parameter, for `with(lock, fn ..)` | refused: E002, no such syntax |
| A trait method that gets `mut` of a private map, called through a generic function | runs |

1. **Split stores** come first. Each loop or task owns its part and results are joined at the end. The rules accept this now.
2. **One owner task with bounded channels** is next, when data must be shared. It needs `receive_wait` and `send_wait` with a deadline,
   and messages that are moved, such as `Buffer(u8)`. A full channel is back pressure.
3. **A lock** is for short changes. The last row of the table shows a form that needs no new syntax:

```text
type Add { name: u64, by: u64 }
impl Change for Add { fn apply(self: mut Self, store: mut Store) { .. } }
sync.change(shared, mut add)        // shared: ref sync.Guarded(Store); locks, applies, unlocks
```

`store` is a `mut` parameter and cannot leave `apply`, so nobody can keep a guard too long. The compiler must refuse three things inside
`apply`: waiting, spawning and a second `change` (a deadlock). Only `core:sync` turns the `ref` into a `mut`. A trap inside ends the
process, so nobody sees a half-changed store. A guard object can come later, once generic records may hold references.

**No async and await.** A loop with a state per client needs none of it; `session.crk` in the HTTP service is one. The suspending calls of
`core:net` keep straight code without colours, but have at most 32 stacks of 8 MiB (read: [threads and task I/O](threads-and-task-io.md)).
That suits a few long conversations.

## 4. Existing programs

- A program without `core:server` has the same generated code on all backends. The module brings its own host operation and its own
  runtime file, which only `server.open` pulls in. The proof is a comparison of hashes over `tests/pass`, as for the listener.
- `core:net` and `core:listener` stay as they are.
- When the HTTP service has moved, `keep`, `watch` and `wait` of `core:listener` have no user left and can go (question 2). Slice L5 of
  the [listener design](listener-design.md) (1,024 places) is replaced by this page; its stop, half-close and address limit move here.
- The interpreter and both Wasm backends give `NoBackend`, as the listener does today.

## 5. Permission and limits

The model of the listener stays. The launcher binds, listens and checks; the program has no call that opens a socket. `core:server` needs
the permission `listen`, its transfers `network`, both off by default.

| Limit | Value | Where |
| --- | --- | --- |
| Connections | `--max-connections`, up to 1,000,000 on Linux, 10,000 on macOS and 512 on opt-in Windows | launcher; required |
| Descriptors | connections + 64 on Linux or + 66 on macOS | launcher |
| One address | `--max-per-address`, no default; an IPv6 /64 counts as one | runtime, before the first byte |
| Waiting clients | the smaller of connections and the system's limit (4,096 on this machine, read from `somaxconn`) | launcher |
| Kernel receive buffer | 64 KiB for each client unless raised, instead of up to 6 MiB (read from `tcp_rmem`) | launcher, on the listening socket |
| Table | once, at `open` | the program's allocator |
| Unfinished requests | one budget for all clients | the program; the HTTP service shows how |

The sockets live in private fields of `Server`, not in a table of the runtime. So nothing is allocated out of sight, and a later version
can have several loops. The price: a mistake in `core/server.crk` could name a wrong socket, which the runtime catches today.

## 6. TLS

The TLS plan (`docs/design/tls-design.md` on branch `docs/tls-design`) gives the library bytes and no socket. That fits. Its first
interface does not: `client.connect` takes a connection and waits, and its server slice plans one task per client, so at most 32. This
loop needs a second interface:

```text
take(mut session, []u8) -> Error!usize          // encrypted bytes from the client; how many were used
read(mut session, mut []u8) -> Error!usize      // plain bytes
write(mut session, []u8) -> Error!usize         // plain bytes in
give(mut session, mut []u8) -> usize            // encrypted bytes to send; also during the handshake
```

- The program watches for writing while `give` has bytes, whatever the HTTP side wants.
- A session is a C pointer and may not enter a task (E304). One loop or one process per core never moves it, so `vendor:` is not needed
  for this.
- A handshake costs about 7 million instructions for both sides together (measured, P-256, TLS 1.3). It needs its own deadline and a limit
  on how many run at once.
- Until then a reverse proxy serves HTTPS.

## 7. The keyed map

The connection table is found by number, and counting by address compares the places at each accept. Neither needs a hash.

[The keyed map](keyed-hash.md) becomes necessary when **strangers choose the keys of a map that lives longer than a request and may hold
more than about 1,000 of them**. 4,000 chosen keys cost 228 million instructions (read, that page), and the cost grows with the square:
about 4 million for 500, 57 million for 2,000 (estimated). The HTTP service already keeps names from clients in `core:map`; its limit of
500 items protects it. So build K1 to K3 before that limit is raised, or with the first cache or session store.

## 8. Attack cases for the tests

| Case | Must hold |
| --- | --- |
| A client for every place, all silent | each ends at its deadline; then new ones get in |
| One byte a second of a request head | ends at the deadline of the request |
| Pipelined requests, no answer read | reading stops; memory stays under the budget |
| All clients send the largest body at once | the budget holds, refusals are 503, small requests go on |
| Connect and reset in a storm, also before `accept` | no place and no descriptor is lost |
| One client always ready, 4,999 with one request each | all are answered within a bounded number of turns |
| A place closed and used again inside one list of events | the old event does nothing |
| Table full, or no descriptor left | the loop sleeps instead of spinning |
| One address opens everything; the same through one IPv6 /64 | its limit holds, others get in |
| A peer outside the range | closed before a byte is read |
| Stop during a request or an answer; two stop signals | whole answers go out, exit before the limit |
| No memory for the table, or for one client | `OutOfMemory` at `open`; one client ends, not the service |
| Malformed or repeated grant variable | `NoGrant` |

Pull requests test 1,000 connections, a nightly run 5,000, both with sanitizers.

## 9. Slices

| | Slice | Size | Useful alone |
| --- | --- | --- | --- |
| S1 | `core:server` on Linux: table, epoll, deadlines, stop signal, `finish`, `address`; launcher limits | L | yes: one program holds 5,000 clients and ends cleanly |
| S2 | The HTTP service on it: no scan over all clients, one budget for requests; `--max-per-address` | M | the first real server; then `core:listener` shrinks |
| S3 | [macOS with `kqueue`](macos-server-decision.md) | M | experimental, with the shared native server contract |
| S4 | `--processes N` | S | several cores for services without shared data |
| S5 | [Windows](#windows-readiness-decision) | L | experimental bounded poll, scalable readiness open |
| S6 | Keyed map, K1 to K3 of its own design | M | more than 500 items |
| S7 | Host tasks beside pool tasks; channels that wait and move their messages; waking `wait` | L | long computations; needs a design of its own |
| S8 | `sync.Guarded` with `sync.change` | M | needs S7 and a design of its own |
| S9 | TLS sessions over bytes, in the TLS library | L | HTTPS without a proxy |

## 10. Alternatives, and why not

- **Wider masks in `core:net`, or a larger `core:listener`.** The first changes every program that imports it. The second waits for a
  token through those masks, so places above 8 would work by name and fail by token.
- **One task or thread per client.** 32 stacks today; at 8 MiB each, 5,000 clients reserve 39 GiB of addresses (calculated).
- **`io_uring` and completion ports.** The kernel then writes into a buffer while the program runs, which the borrow rules would have to
  express.
- **The [C reactor](../../applications/reactor/README.md).** Epoll with a pool works there, but all its network code is trusted C.

## 11. Not proven

These measurements cover Linux. The S3 trial has separate macOS acceptance criteria. Windows capacity remains unmeasured. Loopback hides slow networks. How evenly processes share
clients is not measured. `sync.change` was tried for one fixed store without a real lock, not for every `T`.

## 12. Questions for the owner

1. **Build S1 and S2?** Recommended: yes, Linux first.
2. **Remove `keep`, `watch` and `wait` from `core:listener` after S2?** Recommended: yes.
3. **Processes as the first way to use several cores?** Recommended: yes. Tasks need S7, a change of the scheduler's rules.
4. **Must a launch name the limit for one address, as it must name the range?** Recommended: yes for a range wider than loopback. Behind a
   proxy it is set to the number of connections.
5. **Windows below build 20348 with at most 512 connections?** The [trial](#windows-readiness-decision) applies this limit on every Windows version.

## 13. What was built, and what differs

**S1.** One turn with one active client costs about 1,000 instructions in user space, with 0, 1,000 or 5,000 idle clients beside it
(measured, the service of lines in `tests/fixtures/server`, release build). The table takes 52 bytes for each place and 4.2 KiB.

- **How a mistake in the module is caught** (section 5 left this open). The sockets are in the memory of `Server`, but `core/server.crk` never reads one: it hands the
  table to the runtime with the whole name of the peer. The runtime compares the name with the place, turn included, and the table with its size and the
  address where it was made. So a wrong name, a copy of the table or another block of memory reaches no socket. Unprotected is only a write of the
  module into the table itself; the module has none.
- A name has 47 bits of turn, not 48, so that it stays positive as an `i64`. A place whose turns are used up is retired.
- A peer that is watched for nothing leaves the system's queue. There, epoll would report its end for ever.
- A peer is at most once in the events of a turn: an expired one that is ready too has both marks. A turn reports at most 256 ready and 128 expired
  peers, however long the list is.
- `accept` gives `Full` also when the process has no descriptor left. The door then rests until a `drop`, or for 100 ms. That the door
  rests, and until when, is kept in the table by the runtime alone.
- When the system refuses to watch a peer (no memory, `max_user_watches`), the next `wait` reports it and its transfers give `Lost`.
- The bell for a signal is an `eventfd`, not a pipe: one descriptor instead of two. It stays open to the end of the program, because
  another thread may be in the handler while `close` runs.
- At least 128 clients wait at the door, as with `core:listener`, also with fewer places. The receive buffer has no flag to raise it.
- `--timeout` asks the program to stop as well, and kills it after `--stop-timeout`.
- One grant variable of its own, `CRANK_SERVE`. A program may use `core:listener` or `core:server`; the launcher refuses both together.

**S2.** A request to the HTTP service (`GET /health`) costs 4,940 to 4,950 instructions in user space with 0, 1,000 or 5,000 silent clients beside
it. On `core:listener` it was 3,880 with one client and 4,610 with eight, because each turn looked at every place. The rise for one client is mostly
memory that is taken and given back for each request, so that a silent client holds none. A place takes about 350 bytes of the program
(measured, 10,000 places against 8), the table included; the estimate in section 3 was 1,370 for the session alone.

- **The budget** is 32 MiB for requests that are not whole and answers that are not taken, counted by the capacity of their buffers. Its last quarter is
  kept for clients with at most 16 KiB. Beyond it a request gets 503 and the connection ends. A change that was made keeps its own answer,
  so each client may go beyond the budget by one answer of less than 1 KiB.
- **The limit for one address** counts the places when a client comes: 75,000 instructions with 10,000 places (measured), none
  without a limit. A range beyond loopback requires the flag, as question 4 recommends.
- A client that sends without a pause was heard before its deadline was looked at, so it could go on until the limits of size. Now its time ends.
- A client that is refused sees the end of our side at once, through `finish`, instead of after up to a second.
- When memory runs out, only the client that needed it is closed. Before, the service ended.
- `keep`, `watch` and `wait` of `core:listener` have no user in this repository now, except its tests. They stay until question 2 is answered.

### HTTP work beside idle peers

Three loopback samples at each size sent 1,000 sequential `GET /health` requests over one
active connection. Sampling began after the server had accepted all idle peers. The nightly
job measures the server's CPU time with the default native build. A local run also counted
user-space instructions with `perf stat -e instructions:u` on a release build, enabling the
counter only around the requests. Both runs used Linux 6.8 on x86-64 with Clang 22.1.8.

| Idle peers | Child CPU µs per request, median (range) | Release instructions per request, median (range) |
| ---: | ---: | ---: |
| 0 | 38.9 (37.3–41.1) | 5,003.01 (5,003.00–5,003.06) |
| 1,000 | 43.7 (37.1–48.4) | 5,014.06 (5,014.01–5,014.43) |
| 5,000 | 43.1 (37.2–45.5) | 5,014.06 (5,014.01–5,014.58) |

The release instruction count increased by 0.22% with 1,000 idle peers and stayed flat at
5,000. Run the scheduled CPU measurement locally with the same test and environment switch.

```sh
CRANK_NIGHTLY=1 python3 -m unittest \
  tests.test_http_service.ServiceTests.test_measure_work_per_request_with_idle_peers
```

## Larger Linux tables

For tables with at most 10,000 places, a peer keeps its original 16-bit
place and 47-bit turn. A larger table needs 20 place bits. From high
to low the 64 bits are a zero sign bit, a 41-bit turn, the high six
place bits, the tag `01` and the low 14 place bits. Small place numbers
have `00` in the tag position. Reserved events have `11`. This lets
`server.place` decode an opaque peer without consulting the server.
The runtime compares the complete name before using the socket and
retires a place when its final turn ends.

The Linux grant ceiling is 1,000,000. The macOS trial stays at 10,000.
The [staged exercise](../guides/ci.md#large-linux-connection-trial)
records actual occupancy separately from the table size. Admission skips
address counting only when the address limit equals the table size.

## Windows readiness decision

The first S5 experiment uses one `WSAPoll` loop on every Windows version.
A poll scans up to 512 peer places and the listener. It can report
readiness directly to the existing synchronous `server.wait` API. A
nonblocking read or write finishes before the caller can reuse its
buffer. The scan costs work proportional to the table size even when
only one peer is active. The launcher therefore requires
[`--experimental-windows-server`](../reference/server.md#windows-trial)
and refuses a larger table.

The launcher shares the listener and supplies a stop event. The child
limits each poll to 25 ms so it can check for stop between polls. A shorter
deadline still wins. Include stop latency and idle wakeups when
evaluating this tradeoff. An unhandled process termination cannot drain
in-flight responses.

Check the [Windows contract](../../tests/test_server.py) on a Windows
runner before comparing hosts. Include short event lists, stale peers
after slot reuse, deadlines coinciding with readiness, address quotas,
half-close and stop while waiting. A passing contract alone establishes
no capacity figure.

A separate design would be needed for
[`ProcessSocketNotifications`](https://learn.microsoft.com/en-us/windows/win32/api/winsock2/nf-winsock2-processsocketnotifications).
It must address host availability, deregistration before socket close
and late notifications after slot reuse. Measure the bounded poll with
idle and active peers first. Shared-port processes remain a separate S4
decision.
