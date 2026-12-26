# A listener: services that stay up

Status: partly built.

- Built: slices L1 and L2, native only: `core:listener` and `crank-stream --listen`, with the permission `listen` off by
  default ([reference](../reference/listener.md)). Section 11 says what differs from the text below. The
  [HTTP service](../../applications/http_service/README.md) used them until it moved to [core:server](../reference/server.md). Not run on macOS or Windows yet.
- Not built: L3 to L8, which are not approved: `finish`, `finish_peer`, `Stopping`, `accept_until`, `--client-idle` and
  `--stop-timeout` in the programs and tables below do not exist.

Decisions 1 to 3 of section 10 are approved. Programs 1.1 and 1.2 first ran in a prototype on a copy of 8100bc03 (native, Linux, 2026-12-25);
section 9 says what that proved. The gaps are entries 1 to 4 and 7 of the gap list of the HTTP service, shown again on this base: E144, E331 and E172 are still reported.

## 1. What a service looks like

A new module `core:listener`. The launcher binds and listens; the program gets the open listener and never an address to bind. A client is the existing token
`net.GrantedConnection`, so the transfer calls of [core:net](../reference/net.md) work on it, and today's rules check its close: without the `defer` in 1.1, `client` is E331.

### 1.1 One client at a time
```crk
import "core:listener"
import "core:net"
// Give back what the client sends, until it ends its side or is silent for five seconds.
fn echo(client: mut net.GrantedConnection, stop: ref net.CancelSignal, clock: time.Clock) -> net.TransferError!void {
    mut block = [4096]u8 { repeat 0 }
    while true {
        let limit = time.now(clock) + time.from_seconds(5)
        let n = try net.read_grant_suspending(mut client, mut block, stop, clock, limit)
        if n == 0 { break }
        mut sent: usize = 0
        try net.write_all_grant_suspending(mut client, block[0..n], mut sent, stop, clock, limit)
    }
    try listener.finish(mut client)
}
fn main(system: Host) -> i32 {
    let clock = time.monotonic(system)
    let stop = net.cancel_signal()
    mut door = listener.open(move system) catch { return 3 }
    defer listener.close(move door)
    while true {
        mut client = listener.accept_wait(mut door, 1000) catch |why| {
            if why == listener.Error.WouldBlock { continue }
            if why == listener.Error.Stopping { return 0 }
            return 4
        }
        defer net.discard_grant(move client)
        echo(mut client, stop, clock) catch {}
    }
    return 0
}
```

### 1.2 Many clients in one loop
A token cannot be in a list (E144). The program gives each token to the listener with `keep` and gets a `Peer` for it: a small value that can be copied and names one place in the
listener's table. A `Peer` alone gives no access; every call needs the listener.
```crk
import "core:listener"
// What the program knows about one client. The connection itself stays with the listener.
type Client { peer: listener.Peer, open: bool, held: usize, sent: usize, until: time.Instant, block: [512]u8 }
// Close the client, unless it was only not ready.
fn drop(door: mut listener.Listener, client: mut Client, why: listener.Error) {
    if why == listener.Error.WouldBlock { return }
    listener.close_peer(mut door, client.peer) catch {}
    client.open = false
}
// One transfer for a client that is ready. Then say what it waits for next.
fn step(door: mut listener.Listener, client: mut Client, now: time.Instant) {
    if client.sent < client.held {
        client.sent += listener.write(mut door, client.peer, client.block[client.sent..client.held]) catch |why| { return drop(mut door, mut client, why) }
    } else {
        client.held = listener.read(mut door, client.peer, mut client.block) catch |why| { return drop(mut door, mut client, why) }
        client.sent = 0
        if client.held == 0 {
            listener.finish_peer(mut door, client.peer) catch {}
            return drop(mut door, mut client, listener.Error.UnexpectedEof)
        }
    }
    client.until = now + time.from_seconds(5)
    listener.watch(mut door, client.peer, client.sent == client.held, client.sent < client.held)
}
fn main(system: Host) -> i32 {
    mut heap = system_allocator()
    let clock = time.monotonic(system)
    mut door = listener.open(move system) catch { return 3 }
    defer listener.close(move door)
    let nobody = Client { peer: listener.nobody(), open: false, held: 0, sent: 0, until: time.now(clock), block: [512]u8 { repeat 0 } }
    mut clients = buffer.fill(mut heap, listener.capacity(door), nobody) catch { return 4 }
    let none = listener.Event { peer: listener.nobody(), readable: false, writable: false }
    mut events = [16]listener.Event { repeat none }
    mut stopping = false
    mut busy = true      // a client is still open
    while busy or !stopping {
        let count = listener.wait(mut door, !stopping, mut events, 100) catch { return 5 }
        let now = time.now(clock)
        for event in events[0..count] { step(mut door, mut clients[listener.place(event.peer)], now) }
        while !stopping {
            let line = listener.accept(mut door) catch |why| {
                stopping = why == listener.Error.Stopping
                break
            }
            let peer = listener.keep(mut door, move line)
            clients[listener.place(peer)] = Client { peer, open: true, held: 0, sent: 0, until: now + time.from_seconds(5), block: [512]u8 { repeat 0 } }
            listener.watch(mut door, peer, true, false)
        }
        busy = false
        for at in 0..clients.len {
            if clients[at].open and clients[at].until <= now { drop(mut door, mut clients[at], listener.Error.TimedOut) }
            busy = busy or clients[at].open
        }
    }
    return 0
}
```
The HTTP service takes this shape: its `Buffer(session.Session)` is indexed by slot already. `lines.crk`, `Served`, `serve_all` and `serve.py` go away.

### 1.3 With tasks (not built; needs section 5)
```crk
// With echo of 1.1. A scope with four lines `let a = try spawn group, worker(door, served, stop, clock)` serves four clients at once.
fn worker(door: ref listener.Listener, served: ref sync.Guarded(u64), stop: ref net.CancelSignal, clock: time.Clock) -> listener.WaitError!void {
    while true {
        mut client = listener.accept_until(door, stop, clock, time.now(clock) + time.from_seconds(60)) catch |why| {
            if why == listener.WaitError.DeadlineExceeded { continue }
            if why == listener.WaitError.Stopping { return }
            fail why
        }
        defer net.discard_grant(move client)
        echo(mut client, stop, clock) catch {}
        sync.with(served, fn [](count: mut u64) { count += 1 })
    }
}
```

## 2. The grant

    crank-stream --listen 127.0.0.1:8080 --accept-from 127.0.0.0/8 --max-connections 64 --files ./data --clock --backend native service.crk -- --verbose

| Flag | Meaning | Without it |
| --- | --- | --- |
| `--listen LOCAL` | the launcher binds and listens on this exact numeric endpoint; port 0 takes a free one and prints it | `listener.open` gives `ConnectionNotGranted` |
| `--accept-from RANGE` | a prefix as `net_address.Prefix` reads it, up to 8 times; "anyone" must be typed as `0.0.0.0/0` | the launcher refuses to start |
| `--max-connections N` | the size of the table, 1 to 64 at first | the launcher refuses to start |
| `--client-idle SECONDS` | the runtime shuts down a connection that moved no byte for this long | no limit by the host |
| `--files DIR`, `-- ARGS` | an existing folder as working directory (`--scratch-files` stays); the arguments of `os.args` | no files, no arguments |

- Refused by default on every backend. `--listen` implies `--network` and has no session `--timeout` unless one is given (today: a day at most). New permission: `listen`.
- **Native** (Linux, macOS, Windows): the launcher hands over the listening socket (an inherited descriptor; on Windows as `--shared-socket` does) and keeps no copy. Its number
  and the rule travel in one variable, `CRANK_LISTEN`, which the runtime reads once and hides from `os.env` and from child processes. The runtime checks that it is a listening
  TCP socket on `LOCAL`. Nothing is compiled in: one build (entry 4).
- **Interpreter**: the same variable; `tools/connected_stream/interpret.py` does what the C runtime does. **Both Wasm backends on Node**: the launcher keeps listener and sockets,
  as for grant tables with `--workers`, and four new `env` imports ask it. Same calls and errors.
- **WASI Preview 1** (believed; check at the start of L6): `sock_accept` exists but gives no peer address, there is no bind or listen, and rights say nothing about peers. So a
  guest cannot check the rule. Possible: `--wasi-listen` on our [Wasmtime socket host](../../tools/wasi_socket/README.md), which implements the socket calls itself: the listener
  is descriptor 5, the host checks peer and count inside `sock_accept` and returns a place from 6 on. Another embedder must enforce the rule itself. Components stay E209.

## 3. Accepting

| Call | Result |
| --- | --- |
| `listener.open(move system) -> net.Error!Listener` | takes the grant; the listener must be consumed (E331) |
| `listener.accept(mut door) -> Error!net.GrantedConnection` | never waits. `WouldBlock`: nobody is there. `Full`: no free place. `Stopping`. |
| `listener.accept_wait(mut door, timeout_ms)` | waits that long at most, then `WouldBlock` |
| `listener.accept_until(ref door, ref signal, clock, deadline)` | for tasks: suspends; also `DeadlineExceeded` and `Cancelled` |
| `listener.finish(mut client)`, `finish_peer(mut door, peer)` | half-close: `shutdown` of the sending side, reading goes on (RFC 9112, 9.6) |
| `listener.wait(mut door, incoming, mut events, timeout_ms) -> Error!usize` | the watched peers that are ready; wakes for the door if `incoming` |
| `listener.close(move door)` | stops listening and closes every connection the listener still keeps |

- **Limits and back-pressure.** The table has N places, fixed at the start; the runtime allocates nothing for a connection. While it is full the runtime does not accept: clients
  wait in the kernel queue (backlog `min(N, 128)`), then the kernel refuses them.
- **Peers outside the range** are accepted and closed by the runtime before the program sees them (POSIX cannot refuse earlier), and counted.
- **Stop.** No signal API. On SIGTERM, SIGINT or a Windows console break the runtime closes the listening socket; `accept` then gives `Stopping` and a wait returns. The program
  finishes its clients and returns. After `--stop-timeout` (default 10 s) the launcher kills it.
- **Time limits.** For a token, the deadline arguments that exist. For a peer, the timeout of `wait` and the program's own instants (`until` above). `--client-idle` holds even if
  the program forgets: the socket is shut down, never closed, so the owner still closes it once.
- **In a batch** (entry 7): `net.receive_until(mut group, mut into, cancel)`, one more command of the launcher protocol.

## 4. Holding many connections

| | Table in the library, `Peer` names | `Buffer` of tokens (lift E144) | One task for each connection |
| --- | --- | --- | --- |
| Language change | none | E144, a rule for the end of the buffer, every buffer call reviewed | none in the checker; see section 5 |
| Closed exactly once | by the owner type: the table closes a place once, `close` of the listener the rest | by the compiler (E331) | by the compiler, today's rule for locals |
| Close forgotten | the place stays taken until `--client-idle` or the end; at most N | compile error | compile error |
| Use after close | at run time: `Gone`. A place has a turn count, as `pool.Handle` has a generation | compile error (E160) | compile error |
| Backends | four, alike | four, alike (static only) | waits suspend on native only; elsewhere the tasks run one after another |
| Limit | N of the grant | N of the grant | the spawn lines in the source (E309); 32 stacks of 8 MiB |

**Recommended: the table now, the buffer later.** Only the table was tried. `Peer` is to it what `Handle(T)` is to `Pool(T)` in [handles-design.md](handles-design.md): a checked
name, not an `Id(T)` proven valid, because places are used again. `keep` and `release` move a connection between both worlds, so code that holds one client keeps the compile-time
check. The buffer rule, when it is designed: a `Buffer(T)` whose `T` must be consumed must be consumed itself, only by `buffer.consume_each(move list, f)` where `f` consumes one
element; that call can stand in a `defer`. Elements leave whole through `pop` and `swap_remove`. `clear`, `truncate`, `resize`, `fill`, an assignment to an element and arrays
stay E144. **Defect on this base:** `type S { a: [2]net.GrantedConnection }` is accepted, although SPEC.md says E144.

## 5. Sharing the store between tasks

One loop is enough at first. It cannot race, it is the same on four backends, and the HTTP service's first figures are 350,000 pipelined requests a second on one loop, with one
sync for all clients that were ready. With one store, tasks give straight code, not more speed. Program 1.3 needs: `Listener` as `task.Shareable`, so `accept_until` takes it by
`ref`; accept and close admitted inside a scheduled I/O function (today they must stay outside); `sync.Guarded(T)` with `sync.with`, in which nothing may suspend (E172 stays
right; this is what to use instead); more than 32 stacks. `Guarded` gets its own design.

## 6. Security

- **Without the grant a program can do nothing.** The runtime has `accept` on a socket that the launcher opened, and no `socket`, `bind`, `listen` or `connect`: a test reads the
  undefined symbols of a built service. The rule is checked on the real peer address before the first byte.
- **Resources and leaks.** N places, no allocation per connection. The listener and every accepted socket are close-on-exec, so `core:process` children get none. The table closes
  a place once; a stale `Peer` is refused by its turn. A trap ends the process and the kernel closes all.
- **Slow clients** are not stopped by types. One at a time, a silent client holds the door for its whole deadline (measured: 12 silent clients, 60 s). In a loop it holds one of N
  places. `--client-idle` bounds both. One address can still take all N places: `--max-per-address K` in L5.

## 7. Cost

A program that does not import `core:listener` gets the same generated code on four backends: the runtime text is one file that only `listener.open` pulls in. Measured in the
prototype, which had the calls in `core/net.crk`: two programs without `core:net` had identical C; two with `core:net` and no listener grew by 52,582 bytes of C each, because
every function of an imported module is written. Hence a module of its own; `core:net` gets two `pub(package)` lines.

## 8. Slices

| | Slice | Acceptance |
| --- | --- | --- |
| L1, built | Native: `--listen`, `--accept-from`, `--max-connections`, `--files`, `-- ARGS`; `open`, `accept`, `accept_wait`, `close` | 1.1 serves 2,000 clients one after another, then N at once still get in (no place lost); no grant gives `ConnectionNotGranted`; a peer outside the range reads the end and the program sees nothing; no `bind` symbol |
| L2, built | `keep`, `release`, `Peer`, `read`, `write`, `close_peer`, `watch`, `wait`: Crank code only | 1.2 serves 3,900 clients from 30 threads on 8 places without a wrong byte; a second close and a read by an old name give `Gone`; `close` ends kept peers; the HTTP service drops `lines.crk` and `serve.py` |
| L3 | `finish`, stop on a signal, `--stop-timeout`, `--client-idle`, `net.receive_until` | a client held over the stop gets its whole answer, exit 0, a new client is refused; a silent client is ended by the host limit alone |
| L4 | Interpreter and both Wasm backends on Node | the tests of L1 to L3 on four backends, same output |
| L5 | `CRANK_LISTEN` in HOST-ABI.md for a built binary under any supervisor; N to 1,024; `--max-per-address` | a built service runs from a systemd socket unit without Python; 1,024 clients at once |
| L6 | `--wasi-listen` on the Wasmtime host | the tests of L1 and L2 as a Preview 1 command |
| L7 | Language: `Buffer` of tokens, with a design of its own | reject tests for every call that could drop an element |
| L8 | Tasks: section 5 | 1.3 on native; the other backends run it in order |

**L1 is the smallest slice with which the HTTP service serves clients for ever**, one at a time; with L2, many at once. Together about 60 lines of C and 150 of Crank. Each slice
merges alone, runs its tests on Linux, macOS and Windows through `crank-stream` (port 0, `stdin` closed), and compares the hashes of the generated code with its base.

## 9. Alternatives, and what is proven

Not chosen: **the program binds itself** (every binary then has the code to open sockets); **one process for each client** (`--peer-workers`, inetd: no common store); **a signal
API** (more authority than a stop needs); **`mem.replace` and `match mut`** over eight enum fields (the number stays in the source); **wider masks** (still fixed).

Proven by experiment (a copy, native Linux, load average about 60, with and without the address and undefined-behaviour sanitizers):

- 1.1 and 1.2 pass the checker as printed (there with `net.` names, 8 places, and masks under `wait`). 1.1: 2,000 clients one after another, no wrong byte, open descriptors
  constant. No grant: exit 3. A peer outside the range reads the end.
- 1.2: 3,900 clients from 30 threads on 8 places, no wrong byte, never more than 8 sockets. 12 silent clients ended by the deadline.
- SIGTERM: clients in service got their whole answer, exit 0. A launcher that keeps a copy of the listener leaves late clients hanging.
- A second close and a read by an old name were refused, the freed place was used again, `close` ended two kept peers. The binary asks libc for `accept`, not for `bind`.

Believed, not tried: macOS, Windows, the interpreter, both Wasm backends, Preview 1, more than 8 places, the idle limit, 1.3, section 5, the buffer rule.

## 10. Decisions for the owner

| | Question | Recommendation |
| --- | --- | --- |
| 1 | Who binds, and is there a default peer range? | The launcher only; no default, "anyone" must be typed. |
| 2 | How to hold many connections now? | The table with `Peer` names (L2). `Buffer` of tokens later, as a language design of its own (L7). |
| 3 | A permission `listen` beside `network`? | Yes. A library that may dial should not accept. |
| 4 | May a built binary take the grant from `CRANK_LISTEN` without the launcher? | Yes, in L5. A server should not need Python. |
| 5 | How does a stop arrive? | Through the listener. No signal API. |
| 6 | May the runtime shut down an idle connection by itself? | Yes: shut down, never closed. |
| 7 | Tasks now? | No. One loop first; `sync.Guarded` gets its own design, then L8. |
| 8 | The accepted array of tokens in a record? | Refuse it now with E144, in a small change of its own. |

## 11. Built: L1 and L2, and where they differ from the text above

The programs are [echo-one.crk](../../tests/fixtures/listener/echo-one.crk) and [echo-many.crk](../../tests/fixtures/listener/echo-many.crk); the tests are
`tests/test_listener.py` and `tests/test_http_service.py`. Both acceptance rows of section 8 pass on Linux, also under the address and undefined-behaviour sanitizers.

| Above | Built | Why |
| --- | --- | --- |
| `--max-connections` 1 to 64 | 1 to 8 | a token waits through the masks of `core:net`, which name eight places. More needs a change in `core/net.crk`, and that changes the generated code of every program that imports `core:net` |
| `core:net` gets two `pub(package)` lines | `core/net.crk` is untouched | one more function there changed the C of a `core:net` program (measured). `accept` and `release` make their token with `net.claim_grant` on a place that the runtime has just filled; `keep` arms the runtime, so that the close of the token leaves the connection open and names its place |
| `listener.open -> net.Error!Listener` | `listener.Error!Listener` | `ListenerUnavailable`, `Full`, `Gone` and `WouldBlock` are in `listener.Error`, which includes `net.ReadyError`; `net.Error` could not grow for the same reason |
| backlog `min(N, 128)` | 128 | with N up to 8 a queue of N refuses a burst that the loop serves in milliseconds |
| programs end on `Stopping` | a program ends when `main` returns by its own rule; the launcher's end or `--timeout` kills it | L3 |
| other backends in L4 | `open` gives `ListenerUnavailable` on the interpreter and both Wasm backends, and the launcher refuses them | a clear answer now, the same everywhere |
| a range "as `net_address.Prefix` reads it" | also: every range has the family of `LOCAL`; wildcard, scoped and IPv4-in-IPv6 addresses are refused | an IPv6 listener is IPv6 only, so a range of the other family could admit nobody |
| port 0 "prints it" | one line on stderr: `crank-stream: listening on ADDRESS:PORT` | stdout belongs to the program |
| the runtime reads the variable once | before `main`, in a call that only a program with `listener.open` has | `os.env` and a child started before `open` must not see it either |

- The variable is `CRANK_LISTEN=1,<socket>,<places>,<port>,<local address>,<range>[,<range>...]`. It is private to the launcher and the runtime until L5.
- One new host operation, `host_net_listen`, carries the permission `listen`. The transfers on a client stay `network`.
- `wait` starts behind the peer it reported first the last time, so a short event list starves nobody. `watch` ignores a name that is gone.
- A native build with connections fixed at the build, or with task I/O under `--parallel-io`, has no listener: `ListenerUnavailable`.
- Section 3 lets `accept` fail for any error of the system. Built: an error that belongs to one lost client (accept(2) lists them) is skipped, so that no stranger ends a service.
- A name has 64 bits of turns. With 32, a place that is used 100,000 times a second would come round in half a day, and a name kept that long would be live again.
- `tests/support/listener-places.c` asks the runtime what the library never does: a second token for a place, a keep without a token, a close that fails, a socket that is not TCP.
  `kept` in `core/listener.crk` is the one check that no test can miss: a name is only made with the turn of a kept place, so the turn already decides.
- Not tried: macOS and Windows (cross-compiled and linked, never run). Not provable with a real
  socket on a loopback address: that an IPv6 listener which also takes IPv4 is refused (the system sets IPv6-only for `::1`); there the test answers for the system. The rule for
  such peers is tested without a socket (`tests/support/listener-ranges.c`).
