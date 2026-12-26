# A listener: services that stay up

`core:listener` gives a program a listening TCP socket that the launcher bound, so that it
can accept clients nobody named before and serve them for as long as it runs. The program
never binds, listens or connects: a built program has no such call in it. (On Windows it has
`WSASocketW`, which takes over the socket whose record the launcher wrote, and nothing else.)
The design, with what is not built yet, is in [listener-design.md](../design/listener-design.md);
slices L1 and L2 of it are built.

```sh
./crank-stream --listen 127.0.0.1:8080 --accept-from 127.0.0.0/8 --max-connections 8 \
    --clock --files ./data applications/http_service/main.crk -- --clients 100
```

## The grant

| Flag | Meaning | Without it |
| --- | --- | --- |
| `--listen LOCAL` | the launcher binds and listens on this exact numeric `IPv4:port` or `[IPv6]:port`; port 0 takes a free one | the other modes of `crank-stream` |
| `--accept-from RANGE` | peers of this `ADDRESS/LENGTH` range get in; up to 8 times | the launcher refuses to start |
| `--max-connections N` | connections at once, 1 to 8 | the launcher refuses to start |
| `--files DIR` | an existing folder as the working directory, for `host.files` | no files |
| `--scratch-files` | an empty folder that is removed afterwards | no files |
| `--clock` | the clocks | no clock |
| `--timeout SECONDS` | the program is stopped after this long, with status 1 | no limit |
| `-- ARGS` | the arguments of `os.args` | no arguments |

- There is no default range. Anyone is typed as `0.0.0.0/0`, for IPv6 `::/0`.
- A range holds peers of its own family alone, and every range must have the family of
  `LOCAL`. An IPv6 listener takes IPv6 only, and an IPv4 address inside an IPv6 one
  (`::ffff:a.b.c.d`) is never a peer. Wildcard and scoped addresses are refused.
- The launcher prints `crank-stream: listening on ADDRESS:PORT` on standard error once it
  listens, then starts the program and closes its own copy of the socket. When the
  program ends, nobody listens.
- `--listen` implies `--network`. A program gets what the flags name and standard output;
  one that uses anything else, or that does not use `core:listener`, is not started.
- Up to 128 clients wait in the queue of the system while the program does not accept;
  more are refused by the system.

## One client at a time

`accept` gives the existing token `net.GrantedConnection`, so the transfer calls of
[core:net](net.md#independent-native-grants) work on it and the compiler checks that it is
closed (E331).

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
}

fn main(system: Host) -> i32 {
    let clock = time.monotonic(system)
    let stop = net.cancel_signal()
    mut door = listener.open(move system) catch { return 3 }
    defer listener.close(move door)
    while true {
        mut client = listener.accept_wait(mut door, 1000) catch |why| {
            if why == listener.Error.WouldBlock { continue }
            return 4
        }
        defer net.discard_grant(move client)
        echo(mut client, stop, clock) catch {}
    }
    return 0
}
```

| Call | Result |
| --- | --- |
| `listener.open(move system) -> Error!Listener` | takes the grant. The listener must be closed (E331). `ConnectionNotGranted` without the grant, `ListenerUnavailable` where the backend has no listener |
| `listener.capacity(door) -> usize` | the places, as given with `--max-connections` |
| `listener.accept(mut door) -> Error!net.GrantedConnection` | never waits. `WouldBlock`: nobody is there. `Full`: no place is free |
| `listener.accept_wait(mut door, timeout_ms)` | waits that long at most, then `WouldBlock`. `Full` at once |
| `listener.close(move door)` | stops listening and closes every connection that the listener still keeps |

`open` uses up the `Host`, so a program has one listener, and takes what it needs of the
host before: `time.monotonic(system)`, `os.args(system, ..)`, a folder of `system.files`.

## Many clients in one loop

A token cannot be in a list (E144). `keep` gives the connection to the listener and returns
a `Peer`: a small value that can be copied and names one place of the listener's table.
A `Peer` alone gives no access; every call takes the listener.

| Call | Result |
| --- | --- |
| `listener.keep(mut door, move connection) -> Peer` | the listener owns the connection now and closes it at the latest in `close` |
| `listener.release(mut door, peer) -> Error!net.GrantedConnection` | the connection as a token again; the name is gone |
| `listener.read(mut door, peer, mut into) -> Error!usize` | one read; 0 on a nonempty slice means that the peer ended its side. `WouldBlock` |
| `listener.write(mut door, peer, data) -> Error!usize` | one write of a prefix. `WouldBlock` |
| `listener.close_peer(mut door, peer) -> Error!void` | closes the connection and frees its place |
| `listener.watch(mut door, peer, reads, writes)` | what the next `wait` looks at for this peer |
| `listener.wait(mut door, incoming, mut events, timeout_ms) -> Error!usize` | the watched peers that are ready, as `Event { peer, readable, writable }`; also returns, with 0, for a client at the door if `incoming` |
| `listener.place(peer) -> usize` | the index of the peer among `capacity(door)` places, for a table of the program |
| `listener.nobody() -> Peer` | a name that is never that of a connection |

- A name is checked on every call: a closed or released one, one whose place has a new
  client, and `nobody()` give `Gone`, and nothing is read, written or closed. `watch` ignores
  such a name. A `Peer` cannot be made outside `core:listener` (E206).
- A closed place is used for the next client, so a table indexed by `place` needs no search.
- A peer that closed or failed is reported as ready; the next read or write says what happened.
- When `events` is shorter than the number of ready peers, the next `wait` starts behind
  the first one it reported, so no peer is left out for ever.
- With nothing watched and `incoming` false, `wait` returns at once.

[echo-many.crk](../../tests/fixtures/listener/echo-many.crk) is the whole loop, and
[the HTTP service](../../applications/http_service/README.md) uses the same shape.

## Limits, and how a program ends

- The table has N places and the runtime allocates nothing for a connection. While it is
  full nothing is accepted: clients wait in the queue of the system.
- A peer outside every range is accepted and closed by the runtime before the program sees
  it, without a byte read: POSIX cannot refuse earlier.
- Not built yet (slices L3 to L8 of the design): a clean stop on a signal, a limit for idle
  connections kept by the host, closing the sending side alone, more than 8 places, tasks.
  A program ends when `main` returns, by a rule of its own, such as `--clients N` of the
  HTTP service. Stopping the launcher, or its `--timeout`, ends the program at once and
  with it every connection; nothing is flushed.
- A client that is gone before it is accepted, or that the network reports as lost, is left
  out: `accept` goes on with the next one. `ConnectionOpenFailed` means that the system refuses, such as
  when the process has no descriptor left.
- Ending the launcher with `kill -9` (or the task manager on Windows) leaves the program running
  with its listener; end the program itself then.
- Time limits are the program's: the deadline arguments of the `core:net` calls for a token,
  the timeout of `wait` and its own instants for a peer.

## Permission

`listen` is a permission of its own beside `network` (SPEC.md, "Permissions per library"):
`open`, `accept`, `accept_wait`, `keep`, `release` and `close` need it, and the transfers
need `network`. A library without `listen` in its line cannot accept, even if it may
dial. `crank effects` and `crank fix permissions` name it.

## Backends and systems

| Where | `listener.open` |
| --- | --- |
| native, started by `crank-stream --listen` | the listener |
| native, started in any other way | `ConnectionNotGranted` |
| interpreter, Clang Wasm, Direct Wasm | `ListenerUnavailable`; `crank-stream --listen` refuses these backends before it binds |
| WASI Preview 1 without a socket adapter, components, freestanding | E209 at the import, as for `core:net` |
| native with connections fixed at the build (`--grant-fd`, `--grant-shared`) or with task I/O under `--parallel-io` | `ListenerUnavailable` |

A program that does not import `core:listener` has the same generated code as before on
every backend.

The launcher hands over one inherited descriptor on Linux and macOS, and on Windows one
socket record through a private pipe, as `--grant-shared` does. Its number and the rule
travel in one variable, `CRANK_LISTEN`, which the runtime reads and removes before `main`
runs: `os.env` and child processes never see it, and the listener and every accepted
socket are closed on exec. The runtime takes the grant only if the variable is there
exactly once and well formed and names a listening TCP socket on the granted address and
port. The variable is private to the launcher and the runtime, not a supported interface.
Only a program's own `main` takes the grant; a shared library does not.

Tested on Linux. The macOS and Windows parts compile and link against the headers of both
systems, and have not been run there.
