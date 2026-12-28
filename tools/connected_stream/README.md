# Run Crank over TCP with crank-stream

This standalone host can connect once to an explicitly granted numeric
TCP endpoint on Windows and POSIX. It can also use an inherited
connection or accept explicitly granted peers on an inherited listener. The host checks
the actual peer before handing it to the guest. By default the guest
uses `core:io` streams. With `--network` it claims a typed `core:net`
connection. It never inherits a TCP descriptor or selects a destination.

Use `./crank-stream` from the root of a checkout or unpacked source
archive. Run `./crank-stream --help` for the supported options. The command
requires Python 3. On Windows run `python crank-stream` in place of
`./crank-stream`. POSIX hosts must have `poll` and `MSG_DONTWAIT`. Keep
the source tree together. You can symlink the launcher into your PATH or
invoke it by absolute path. Relative source paths resolve from your working
directory.

Choose one mode and replace the example source with your Crank entry file.

| Mode | Required options |
| --- | --- |
| [Listen for a service that stays up](#listen-for-a-service) | `--listen LOCAL --accept-from RANGE --max-connections N` |
| [Request one connection](guest-endpoints.md) | `--network --guest-dial --peer PEER` or `--network --guest-listen LOCAL --peer PEER` |
| [Ordered guest batch](#several-connections-in-one-guest) | `--network --guest-dial --peer FIRST --also-peer SECOND` or `--guest-listen LOCAL` in place of `--guest-dial` |
| Connect once | `--connect DESTINATION --peer GRANT` |
| [Hand over the socket itself (Linux and macOS)](#hand-over-the-socket-itself) | `--direct --connect ENDPOINT` |
| [Connect with TLS (POSIX)](tls.md) | Add `--tls-ca FILE --tls-server-name NAME` to either outbound connect mode |
| [Connect by pinned name](names.md) | `--connect-name NAME:PORT --name-record NAME=ENDPOINT --peer GRANT` |
| Use an existing connection (POSIX) | `--fd FD --peer GRANT` |
| Accept once (POSIX) | `--fd FD --accept-local LOCAL --peer GRANT` |
| [Accept in order (POSIX)](#accept-in-order) | `--fd FD --accept-local LOCAL --peer FIRST --next-peer SECOND` |
| Use an existing connection (Windows) | `--shared-socket MODE --peer GRANT` |
| Accept once (Windows) | `--shared-socket MODE --accept-local LOCAL --peer GRANT` |
| [Accept in order (Windows)](#accept-in-order) | `--shared-socket MODE --accept-local LOCAL --peer FIRST --next-peer SECOND` |

## Hand over the socket itself

```sh
./crank-stream --direct --connect 127.0.0.1:8080 --clock --files ./data client.crk -- --verbose
```

In the other modes the launcher stands between the program and its connection. A program that waits with a deadline, or
speaks [TLS itself](../../docs/reference/tls.md), needs the socket. With `--direct` the launcher connects, gives the
socket to the native program and keeps no copy. The program takes it with `net.take_grants` and `net.claim_grant`. This
mode takes none of the options of the others.

- Use `--connect ENDPOINT` up to eight times to grant exact numeric addresses and ports. The first is slot 0 and
  the second is slot 1. Each endpoint gets one attempt and skips name lookup.
- `--files DIR` makes an existing folder the working directory, `--clock` grants the clocks, and the words after `--` are
  the arguments of `os.args`. A program with any other effect is refused before anything is connected.
- Standard input, standard output and standard error are inherited. Use `--output FILE` to stage
  standard output beside `FILE` and replace it atomically only on a zero exit status. The new
  file has mode `0600`. The launcher accepts a new path or an existing regular file, and resolves
  it from the launcher's working directory. Standard error remains on the inherited descriptor.
- `--allow-c NAME` lets one library of the program use C, which no other grant then limits.
- With `--connect`, `--timeout SECONDS` (30 unless given) limits each connection and then the program.
- SIGTERM, SIGINT and SIGHUP end the program with the launcher. After SIGKILL the program goes on by itself, without a limit.

### Resolve a direct connection

Use `--resolve NAME:PORT` to grant one lookup before connecting. Supply one or more
`--allow-address IP_OR_CIDR` entries from trusted configuration and set
`--resolve-attempts N` between 1 and 8. All entries must use the same address family.
The name uses the [single-use DNS grant](../../docs/reference/dns.md#authority-and-results)
rules and the operating system resolver runs in the same isolated worker. The entries
authorize the destination addresses independently of the lookup. The port is fixed
by the grant.

The supervisor tries permitted addresses in resolver order within the attempt limit.
A TCP failure can advance to the next permitted address. No guest starts if the
lookup returns no addresses, if every address is denied or if every attempt fails.
The first successful connection is handed to the guest in slot 0. The original
name, in the spelling supplied to `--resolve`, is the first guest argument.
Any words after `--` follow it. HTTPS clients use that name to check the certificate.

In this mode, one `--timeout` budget starts after the native build and covers the
lookup, all TCP attempts and the guest process, including TLS. The resolver worker
also has its own five-second cap. See the [HTTPS example](../../applications/https_get/README.md)
for a complete command.

## Listen for a service

```sh
./crank-stream --listen 127.0.0.1:8080 --accept-from 127.0.0.0/8 --max-connections 8 \
    --clock --files ./data service.crk -- --verbose
```

The launcher binds and listens on the exact numeric `LOCAL`, starts the native program with
the open listener and keeps no copy of it. The program takes it with `listener.open` of
[core:listener](../../docs/reference/listener.md) and can only accept: it never gets an
address to bind. This mode is chosen by `--listen` among the launcher's own words, takes
none of the options of the other modes, and leaves them as they are.

- `--accept-from RANGE` is required, up to 8 times: an `ADDRESS/LENGTH` range of the
  family of `LOCAL`. There is no default; anyone is typed as `0.0.0.0/0` (IPv6: `::/0`). A
  peer outside every range is closed before the program sees it.
- `--max-connections N` sets the number of open connections allowed at once.
  Choose 1 to 8 for `core:listener`. For [core:server](../../docs/reference/server.md)
  the table can hold up to 1,000,000 places on Linux or 10,000 on macOS.
  The launcher needs at least N + 64 file descriptors on Linux or N + 66 on macOS.
  It can raise its soft limit within the existing hard limit. Available memory,
  application state per client and host resources determine how many clients can
  actually connect and receive service.
- `--max-per-address N` is for `core:server`: the connections of one address, or one IPv6 /64, at once.
  Required when a range goes beyond loopback.
- Port 0 takes a free port. Once it listens the launcher prints
  `crank-stream: listening on ADDRESS:PORT` on stderr.
- `--files DIR` makes an existing folder the working directory, `--scratch-files` an empty
  one that is removed afterwards. `--clock` grants the clocks. The words after `--` are the
  arguments of `os.args`. Nothing else is granted: a program with any other effect, or
  without `core:listener` or `core:server`, is refused before the launcher binds.
- `--backend native` is the default here and the only one. The other backends have no
  listener (`listener.open` gives `ListenerUnavailable` there) and are refused with that message.
- There is no session timeout unless `--timeout SECONDS` (at most 86400) is given; then
  the program is killed and the status is 1. Stopping the launcher kills the program too.
- A program with `core:server` is asked to stop with SIGTERM in both cases and gets `--stop-timeout SECONDS`,
  10 without it, to let its clients finish.
- The launcher's environment goes to the program with one more variable, `CRANK_LISTEN` or `CRANK_SERVE`,
  that the program's runtime removes before `main`. On Linux and macOS the socket is an
  inherited descriptor; on Windows its `socket.share` record goes through a private pipe.

Run the tests with `python3 -m unittest tests.test_listener tests.test_server`.

## Allow a library that uses C

A guest with `extern` or `unsafe` is refused. `--allow-c NAME` lets one library of the
guest use both, and link the [C inputs](../../SPEC.md#c-inputs-of-a-library) it brings.
Repeat it for each such library. It needs `--backend native`, also with `--listen`, and
the guest's own `crank.toml` must accept the library with `allow-c` and `allow-unsafe`.

```sh
./crank-stream --connect 127.0.0.1:9000 --peer 127.0.0.1:9000 --backend native --allow-c fast guest.crk
```

C and `unsafe` in the guest itself, or in a library that is not named, stay refused; C also
in code that nothing calls. **C is not limited by the other grants:** it can open files and
connections that the guest was not given. Allow only a library that you trust with
everything the launcher's user can do.

## Grant a typed connection

Add `--network` to any mode for a program using
[`core:net`](../../docs/reference/net.md). Choose `--backend interpreter`,
`native`, `wasm` or `direct-wasm`. The two Wasm backends use Node and
[hosted `env` imports](../../HOST-ABI.md#network-channel). With a service
listening on the granted loopback endpoint, run the
[echo guest](../../tests/fixtures/stream-net.crk).

```sh
./crank-stream tests/fixtures/stream-net.crk --backend native --network \
  --connect 127.0.0.1:8080 --peer 127.0.0.1:8080
```

The program sends `ready`, echoes the bytes it receives, sends `done`
after peer EOF and closes the connection. For a self-contained loopback
run, use the Python example below with `tests/fixtures/stream-net.crk` as
the source and `--network` appended to the launch arguments.

The launcher supplies two dedicated byte pipes for a preconnected stream.
`net.take(move system)` claims them once. Use `net.read` and `net.write`
with a mutable connection and loop on short transfers. A successful
write counts bytes accepted by the relay pipe. It does not confirm
delivery to the peer. `net.close` and `net.discard` consume the connection
and close the guest pipe ends. The launcher drains queued output and
releases its TCP socket on session exit. The guest's standard input is
empty and ordinary output stays local. On Windows with either Wasm backend,
Node reserves its child-process stdin and stdout pipes for the network
channel. Guest writes to standard output, including `print`, go to local
stderr. On POSIX those writes go to local stdout.

A project must allow the `network` effect. Permission alone supplies no
connection. Ordinary execution without a grant returns `ConnectionNotGranted` from
`net.take`. The launcher rejects network programs without `--network`
and rejects `--network` for programs without a network effect.

Add `--clock` with `--network` to grant the guest the clock effect,
including clock reads and sleep. This lets a guest set a monotonic
[task deadline](../../docs/reference/net.md#cancellation-and-deadlines)
on an exact socket transfer. A project with a permissions table must
also allow `clock`. On Windows, both Node-hosted Wasm engines use private
nonblocking byte pipes when the launcher grants the clock. The launcher
keeps its separate session timeout.

## Node Wasm workers

Use `--workers N` with `--backend wasm` or `--backend direct-wasm` and
`--network` to run a worker program on a preconnected stream. Use
`--connect`, `--connect-name`, or the platform's inherited-socket grant
to supply the connection. The guest claims it with `net.take`. A worker
budget is 1 to 8. Repeat `--read-file PATH` for the regular files the
program reads. Relative paths resolve in the launcher's working directory.

Add `--clock` when the program uses monotonic task deadlines. A timed
transfer can report a partial prefix and resume on the same connection.
The [worker network example](../../tests/fixtures/wasm-worker-network.crk)
pairs a receive with an independent file read.

For guest-requested connections, use `--guest-dial` or `--guest-listen LOCAL`
in place of `--connect`. Both worker runners support one request with
`net.dial` or `net.accept_once`, or two to eight successive requests with
`net.batch` and repeated `--also-peer` grants. The caller negotiates each
endpoint. A batch has one active socket, which must be disconnected before
the next request. The worker pool can run between requests.

This [example](../../tests/fixtures/wasm-worker-batch.crk) expects a source
on port 8001 that supplies two bytes and a sink on port 8002. It toggles
the low bit of each byte in a task group and sends both results to the sink.

```sh
./crank-stream tests/fixtures/wasm-worker-batch.crk --backend direct-wasm \
  --workers 2 --network --guest-dial --peer 127.0.0.1:8001 --also-peer 127.0.0.1:8002
```

## Several connections in one guest

On POSIX and Windows, all four backends can keep one program running
across two to eight explicitly authorized connections. For example, an
aggregator can keep a running total while it reads one response from each
service. Give each service a separate slot, in order, even when two slots
use the same address.

```sh
./crank-stream aggregate.crk --backend native --network --guest-dial \
  --peer 127.0.0.1:8080 --also-peer 127.0.0.1:8081 --timeout 15
```

The example reads one byte from each service. Only the launcher holds sockets.

```crk
import "core:host"
import "core:net"
import "core:net_address"

fn main(system: host.Host) -> i32 {
    let a = net_address.parse_endpoint("127.0.0.1:8080") catch return 1
    let b = net_address.parse_endpoint("127.0.0.1:8081") catch return 1
    mut group = net.batch(move system) catch return 2
    defer net.discard_batch(move group)
    mut total: u32 = 0
    mut byte = [1]u8 { 0 }
    for peer in [2]net_address.Endpoint { a, b } {
        net.dial_next(mut group, peer) catch return 3
        let n = net.receive(mut group, mut byte) catch return 4
        if n == 0 { return 5 }
        total += byte[0] as u32
        net.disconnect(mut group) catch return 6
    }
    print(total)
    return 0
}
```

For a server, replace `--guest-dial` with `--guest-listen LOCAL` and
`net.dial_next(mut group, peer)` with `net.accept_next(mut group, local, peer)`.
Pass the same parsed local endpoint each time. Each peer must connect from
the granted source IP and port. The launcher binds and starts listening
only after the first matching request. It reuses that listener and closes
it after the last accept. A wrong source closes the entire batch.

A single `--timeout` covers the session after launch, including all requests
and transfers. Batch mode rejects `--idle-timeout` and `--request-bytes`.
A timeout may terminate the guest before it receives a typed error.
On Windows the launcher also enforces this budget while a guest has
stopped reading replies from the private pipe.
See [batch transfer semantics](../../docs/reference/net.md#ordered-batches).

## Connect once

Use `--connect` for the requested destination and `--peer` for the exact
endpoint allowed by the launcher. Take the grant from trusted configuration
independently of the request. The two values must have identical numeric
address bytes, address family and port. Equivalent IPv6 spellings match.

```sh
./crank-stream tools/connected_stream/reply.crk \
  --connect 127.0.0.1:8080 --peer 127.0.0.1:8080 --backend native
```

This command expects a TCP service at the specified address. To try it
with a local peer, run this Python example instead.

```python
import socket
import subprocess
import sys

with socket.socket() as listener:
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    listener.settimeout(15)
    target = f"127.0.0.1:{listener.getsockname()[1]}"
    args = [sys.executable, "crank-stream",
            "tools/connected_stream/reply.crk",
            "--connect", target, "--peer", target]
    with subprocess.Popen(args) as child, listener.accept()[0] as peer:
        with peer.makefile("rb") as responses:
            assert responses.readline() == b"ready\n"
            peer.sendall(b"hello\n")
            assert responses.readline() == b"hello\n"
            peer.shutdown(socket.SHUT_WR)
            assert responses.readline() == b"done\n"
        assert child.wait() == 0
```

A mismatched grant fails before compilation or socket creation. The
host checks the program's allowed effects before connecting. It performs
one numeric connection attempt without DNS, retries or fallback. A
refusal, timeout or unexpected peer closes the socket and prevents guest
startup. This is a plain TCP stream without TLS or peer authentication.

## Use an inherited connection on POSIX

The launching process must pass an open descriptor numbered 3 or higher.
Passing an integer without inheriting the socket fails. Use `--fd` for
this mode and for listener mode. These modes never initiate a connection.

```sh
./crank-stream tools/connected_stream/reply.crk \
  --fd 3 --peer 127.0.0.1:8080 --backend native --timeout 30
```

Here is a complete loopback example. The launcher supplies the grant
from the listener it created. For an existing service, take the expected
peer from trusted configuration independently of the socket being checked.

```python
import socket
import subprocess

with socket.socket() as listener:
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    with socket.socket() as stream:
        stream.connect(("127.0.0.1", port))
        with listener.accept()[0] as peer:
            fd = stream.fileno()
            args = ["./crank-stream",
                    "tools/connected_stream/reply.crk", "--fd", str(fd),
                    "--peer", f"127.0.0.1:{port}", "--backend", "interpreter"]
            with subprocess.Popen(args, pass_fds=(fd,)) as child:
                stream.close()
                with peer.makefile("rb") as responses:
                    assert responses.readline() == b"ready\n"
                    peer.sendall(b"hello\n")
                    assert responses.readline() == b"hello\n"
                    peer.shutdown(socket.SHUT_WR)
                    assert responses.readline() == b"done\n"
                assert child.wait() == 0
```

## Accept one connection on POSIX

Add `--accept-local` with the exact address and port of an already
listening TCP socket. In this mode `--peer` is the allowed **source**
address and port of the incoming connection. Both grants are required.
The host checks the bound address before accepting. It checks both
endpoints of the first accepted socket before compiling or starting
the guest. A denied peer is closed and the command fails without taking
a second connection.

Here the trusted launcher allocates the client port before starting the
host. Use a configured source port for a known peer. An address and port
check alone cannot authenticate a remote user.

```python
import socket
import subprocess

with socket.socket() as listener, socket.socket() as client:
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    client.bind(("127.0.0.1", 0))
    fd = listener.fileno()
    args = ["./crank-stream",
            "tools/connected_stream/reply.crk", "--fd", str(fd),
            "--accept-local", f"127.0.0.1:{listener.getsockname()[1]}",
            "--peer", f"127.0.0.1:{client.getsockname()[1]}"]
    with subprocess.Popen(args, pass_fds=(fd,)) as child:
        client.connect(listener.getsockname())
        with client.makefile("rb") as responses:
            assert responses.readline() == b"ready\n"
            client.sendall(b"hello\n")
            assert responses.readline() == b"hello\n"
            client.shutdown(socket.SHUT_WR)
            assert responses.readline() == b"done\n"
        assert child.wait() == 0
```

Give the host exclusive use of the listener while it waits. A timed
accept temporarily changes the shared descriptor's blocking mode. The
host restores the original mode on success, refusal or timeout and closes
its inherited copy before launching the guest. The caller retains its
own listener.

<a id="accept-in-order-on-posix"></a>

## Accept in order

For a known sequence of clients, add one `--next-peer` per additional
source address and port. The supervisor supplies a listening socket and
reserves each client's exact source port. Use `--fd FD` on POSIX or
[`--shared-socket MODE` on Windows](#share-a-connection-or-listener-on-windows).
Each grant starts a fresh guest. Use [`--also-peer`](#several-connections-in-one-guest)
instead to retain state in one guest.

This POSIX example serves two clients using the
[four-byte echo program](../../tests/fixtures/stream-net-exact.crk).
The supervisor passes its listening socket as descriptor 3.

```sh
./crank-stream tests/fixtures/stream-net-exact.crk --network --backend native \
  --fd 3 --accept-local 127.0.0.1:8080 \
  --peer 127.0.0.1:9000 --next-peer 127.0.0.1:9001
```

The host validates the entire list before accepting. The default,
`--parallel-peers` and `--poll-peers` allow up to eight distinct peers, including the first.
`--peer-workers` allows 32. All peers must match the listener's family. Each
connection must match the next grant exactly. A later grant never authorizes
an earlier arrival. The host keeps its private listener copy for the batch
and restores the shared blocking mode after each accept. Give it exclusive
use of the listener until it exits.

Each peer gets fresh pipes, a fresh build directory and one new guest
process. Keep the source and build inputs stable throughout the batch.
With `--network`, each guest uses `net.take` once. Both standard streams
and typed connections work on all four backends. Setup, session, idle and request byte
limits apply separately to each peer. No guest gets the listener.

By default the host finishes and reaps each guest before attempting another accept.
A denied connection, timeout, build or relay error, or nonzero guest exit
ends the batch immediately with the usual single-session status. No
request is retried and completed sends stand. After the last grant the
host closes its listener copy without accepting any extra connection.
Any queued connections remain with the supervisor.

### Parallel peer sessions

Add `--parallel-peers` to an inherited or shared listener with two to eight explicitly
listed peers. The launcher prepares one isolated guest per grant, then
accepts the entire list in order. **All clients must connect before any
guest starts.** An admission failure closes already accepted sockets and
starts no guest. The listener remains with the supervisor.

After admission, the host runs a separate relay and guest process per
peer. Each session closes its own socket on completion, even if a sibling
has yet to receive input. The host waits for all sessions and reports the
first failure in grant order. A guest failure leaves siblings running under
their own timeouts. On POSIX, SIGINT or SIGTERM to the launcher cancels
active relays, terminates unfinished guests and waits for cleanup. OS operations may delay
shutdown. Bytes already sent stay delivered. There is no replay.

On Linux, this example uses two independent scratch directories. Each
client can stage the first record while the other waits for further bytes.

```sh
./crank-stream tools/connected_stream/reverse.crk --backend direct-wasm \
  --fd 3 --accept-local 127.0.0.1:8080 --parallel-peers --scratch-files \
  --peer 127.0.0.1:9000 --next-peer 127.0.0.1:9001
```

All four backends support both the standard stream protocol and
`--network`. Local diagnostics from simultaneous guests can interleave. Budget memory, disk and descriptors per guest.
The flag changes scheduling across connections only. Within a guest, task
execution follows its usual backend rules.

### Multiplex guest pipes and sockets

Use `--poll-peers` to run a single event loop for two to eight isolated
guests on POSIX or Windows. As with `--parallel-peers`, the supervisor must have
queued every connection in grant order before any guest can reply.

```sh
./crank-stream tools/connected_stream/reply.crk --backend native \
  --fd 3 --accept-local 127.0.0.1:8080 --poll-peers --idle-timeout 10 \
  --peer 127.0.0.1:9000 --next-peer 127.0.0.1:9001
```

On POSIX [the scheduler](_readiness.py) waits on sockets, nonblocking
pipes and monotonic timers. Each ready task gets one turn per poll round.

On Windows, use CPython 3.11 or newer. Add `--poll-peers` to the
[shared listener](#share-a-connection-or-listener-on-windows) command
with at least one `--next-peer`. The [Windows scheduler](_iocp.py) uses
one asyncio completion port for all admitted Winsock sockets and
overlapped guest pipes. Each guest continues using synchronous handles.
Only the launcher sees the completion port. The same mode supports
standard streams and `--network` on all four backends.

On both platforms each relay
keeps at most 64 KiB of pending data per direction and suspends the
corresponding read until that buffer drains. A slow reader therefore
cannot fill an unbounded host queue. The scheduler covers relay I/O only.
Compilation, ordered admission, guest startup and filesystem operations
remain synchronous. Each guest still has a separate process.

Guest exit codes are joined in grant order. A host error, a session or idle
timeout or a handled interruption cancels the group and reaps unfinished guests.
Previously transferred bytes stay delivered. For example, the command
above cancels both guests if either has no TCP activity for ten seconds.
Use `--parallel-peers` for independent relay timeouts.

### Start guests as peers arrive

Use `--peer-workers N` with an inherited POSIX listener or a Windows
shared listener and 2–32 exact grants. Set N from 1 to 8. This mode is
mutually exclusive with `--parallel-peers` and `--poll-peers`. Clients connect in grant order. Each admitted guest
can start before the next peer arrives.

```sh
./crank-stream tools/connected_stream/reply.crk --backend native \
  --fd 3 --accept-local 127.0.0.1:8080 --peer-workers 2 \
  --peer 127.0.0.1:9000 --next-peer 127.0.0.1:9001 --next-peer 127.0.0.1:9002
```

At most N sessions can be preparing, accepting or running in total.
While all slots are occupied, additional connections stay on the listener
queue. Any completed session can free a slot after closing its socket,
reaping its guest and removing its temporary directory. In this example
the third client can receive a greeting as soon as the second guest
finishes, even if the first guest is still running. Setup timeout starts
at each accept. Waiting for a slot and compilation are outside that budget.

A guest or relay failure leaves other grants eligible. After all sessions
finish, the launcher reports the first failure in grant order. This also
applies at width one. A build or admission error stops admission and
cancels active sessions. On POSIX, SIGINT and SIGTERM do the same. Previously sent bytes
remain delivered. Active relays, guests and private scratch files are
cleaned up before exit. The supervisor retains the original listener and
any unaccepted connections.

## Share a connection or listener on Windows

Run the following launcher with CPython on Windows from the checkout root.
It starts `python crank-stream`, uses the new process ID to share the
socket and writes the binary sharing record to a private stdin pipe. The
host expects one record of at most 4096 bytes followed by EOF. For a
single connection the handoff and any accept share the setup timeout.
Guest stdin is a separate pipe.

For [ordered admission](#accept-in-order), add `--next-peer` for each
additional client. Share the listener once. The handoff gets one
`--timeout` budget and each accept gets a fresh budget. Guest compilation
and waits for a worker slot are outside the accept budget.
`--parallel-peers`, `--poll-peers` and `--peer-workers N` work with a shared listener.
Choose only one of these flags or omit all three for sequential sessions.

```python
import socket
import subprocess
import sys

def launch(sock, peer, local=None):
    mode = "blocking" if sock.gettimeout() is None else "nonblocking"
    argv = [sys.executable, "crank-stream", "tools/connected_stream/reply.crk",
            "--shared-socket", mode, "--peer", peer, "--timeout", "15"]
    if local is not None:
        argv.extend(["--accept-local", local])
    child = subprocess.Popen(argv, stdin=subprocess.PIPE)
    try:
        with child.stdin:
            child.stdin.write(sock.share(child.pid))
        return child
    except BaseException:
        child.kill()
        child.wait()
        raise

def address(sock):
    return "127.0.0.1:" + str(sock.getsockname()[1])

for share_listener in (False, True):
    with socket.socket() as server, socket.socket() as client:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        server.settimeout(15)
        client.bind(("127.0.0.1", 0))
        client.settimeout(15)
        peer = address(client)
        client.connect(server.getsockname())
        if share_listener:
            child = launch(server, peer, address(server))
        else:
            with server.accept()[0] as connected:
                child = launch(connected, peer)
        with child, client.makefile("rb") as responses:
            assert responses.readline() == b"ready\n"
            client.sendall(b"hello\n")
            assert responses.readline() == b"hello\n"
            client.shutdown(socket.SHUT_WR)
            assert responses.readline() == b"done\n"
            assert child.wait(timeout=15) == 0
```

Pass a socket that the launcher already owns. The launcher above chooses
both loopback endpoints. In a service use independent trusted peer and
local grants. The host checks a connected peer before reading. In
listener mode the host checks the bound address before accepting and
checks the source of the first connection before running the guest.
The host never binds a new socket in either mode.

Give the host exclusive access until it exits. Winsock shares the
blocking flag across copies and cannot report its original value.
Use `blocking` for a blocking socket and `nonblocking` for a nonblocking
socket or one with a finite Python timeout. The host restores this mode
on cleanup and closes its own copy. The launcher may close its copy
after `share` succeeds. A retained connection can delay EOF at the peer.
Do not log, reuse or forward the sharing record.

## Send a fixed request and wait for a response

Some peers wait for TCP EOF before sending their reply. Set
`--request-bytes N` to send exactly N bytes from guest stdout and then
shut down the connection's write side. The peer can still send a reply.
Use `io.write_stream` for the request so the bytes reach the host before
the guest blocks on `io.read` or `io.read_exact`. The count includes all
stdout bytes, including text from `print`. With `--network` the count
applies only to `net.write` bytes and excludes guest stdout.

N ranges from 0 to 18446744073709551615. Zero finishes the write side at
session start. The limit applies across all writes and counts only bytes
accepted by TCP. Guest output ending early or producing any extra byte
fails the session with status 1. No excess byte reaches the peer. Bytes
already sent cannot be recalled. The session and idle deadlines still apply.

Use this option only with exclusive control of the connection. TCP
shutdown affects every inherited or shared copy of that connection,
including copies retained by the launcher. In listener mode only the
accepted connection is affected. Without this option, output remains
open for normal duplex use until the session ends.

## File tasks on a TCP stream

On Linux with `/proc/self/fd` and with the native backend on Windows,
`--scratch-files` supplies a new empty working directory for each guest.
This adds the `files` effect for directory-relative operations. The launcher continues to reject `anywhere`,
including `fs.open_path`. Project permissions still apply. The guest sees
neither the source directory nor build artifacts through its directory
token. The launcher removes the temporary tree after the guest exits,
including on an error or session timeout. This is scratch storage with no
disk quota. Use trusted code and bound its writes.

[reverse.crk](reverse.crk) receives a one-byte unsigned count followed by
that many four-byte records. The answer contains just the records in
reverse order, preserving byte order within each record. For example,
the input `\x02abcd1234` yields `1234abcd`. An early EOF returns status 3
with no response. A file or other I/O error returns 4. A send failure
can leave a partial response.

With a connected descriptor 3 and the peer below, run

```sh
./crank-stream tools/connected_stream/reverse.crk --scratch-files \
  --backend direct-wasm --fd 3 --peer 127.0.0.1:9000
```

The example works with all four backends through the standard stream
relay. Each sequential task scope writes a record to disk before reading
the next from TCP. The guest checks the final close before reopening the
file. It joins each positioned read before sending that record. This
uses at most 1,020 bytes of file contents. The host can read ahead on
the connection. It does not schedule guest I/O on worker threads.

For native guest I/O scheduling on Linux, macOS or Windows, pass
`--backend native --network --parallel-io --threads 2`.
On Linux or Windows, add `--scratch-files` if the guest needs files. The thread
budget belongs to the guest. The caller inside the guest runs one
stream transfer, while workers can run independent file operations
or compute tasks from the same `join_all` scope. See
[mixed stream scheduling](../../docs/design/threads-and-task-io.md#mix-a-stream-transfer-with-file-or-compute-tasks)
for the scope shape and file checks.

## Operating limits

- Select `interpreter` (default), `native`, `wasm` (Clang Wasm) or
  `direct-wasm`. `--listen` runs native programs only. Native and Clang Wasm require Clang. Both Wasm paths
  require Node. The interpreter allows 50 million steps.
- Supply an exact peer such as `127.0.0.1:8080` or `[::1]:8080`. Use a
  nonzero decimal port without leading zeroes. Unspecified addresses,
  IPv4-mapped IPv6 addresses and zone identifiers are refused.
- Supply trusted Crank source. The tool checks reachable host effects and
  permits input, output and the explicit network, clock and scratch grants when requested.
  It also rejects native-only features. This check does not sandbox
  arbitrary code.
- In the default relay mode, use `io.read` and `io.write_stream`.
  Reads may be short. Native text output can be buffered. Guest stdout,
  including printed text, goes to the peer. Stderr stays local. Use
  explicit status returns for binary protocols because a fallible main
  can write an error message to stdout.
- Give the session exclusive access. The relay can read ahead and keeps
  one pending chunk of at most 64 KiB in each direction, in addition to
  kernel buffers. EOF from the peer closes guest input while output
  continues. The host closes its descriptor on exit. Without `--request-bytes`,
  copies held by the launcher must also close before the peer can observe EOF.
- `--timeout` sets a time limit in seconds (default 30, maximum 86400).
  Connection setup (connect or accept) and the guest session each have
  this budget.
  The guest timer starts at launch and includes interpreter loading.
  Ahead-of-time builds are excluded. A setup timeout starts no guest.
  A session timeout kills the guest.
- Add `--idle-timeout SECONDS` to end a stalled guest session early.
  The optional limit accepts positive values up to 86400 seconds and
  starts at guest launch. Each successful TCP send or receive of at
  least one byte restarts the idle timer. EOF, pipe activity and socket
  readiness alone leave it unchanged. The earlier deadline wins, so
  ongoing traffic cannot extend the overall `--timeout` budget. An idle
  timeout also kills and reaps the guest and closes the host's socket.

## Exit status and cleanup

A completed run returns the guest exit status. Usage errors return 2.
A refused grant, compilation failure, socket error or timeout returns 1.
Host diagnostics go to stderr. Guest programs may also return 1 or 2.

Except with `--poll-peers`, the Windows relay uses two threads because Winsock cannot poll
anonymous pipes. On timeout the host kills the guest to unblock pipe I/O
and joins both threads before closing the socket. The TCP waits in those
threads last at most 200 ms each. Windows rejects `--fd`. POSIX rejects
`--shared-socket`.

On POSIX, stopping the host with SIGINT or SIGTERM during transfer kills and reaps
the guest, closes the host's descriptors and removes the temporary build
directory. The host exits with 130 or 143 respectively. A guest terminated
by a signal yields 128 plus the signal number.

Run the integration tests with
`python3 -m unittest discover -s tests -p test_connected_stream.py`.


### Independent native TCP grants

The same grant arguments also work with `--backend wasm --workers N` or
`--backend direct-wasm --workers N`. The [worker transport](../../docs/reference/wasm-workers.md#independent-tcp-grants)
keeps the validated sockets in the launcher. Each waiting transfer occupies
a worker or the caller. Use `--clock` for deadlines.

On Linux and macOS, add up to seven `--grant-fd FD,PEER` arguments to a native
`--network --fd FD --peer PEER` invocation. Every descriptor must be an
inherited connected TCP socket and match its exact numeric peer. Each slot
names a different socket. On macOS, both local and remote addresses and ports
identify a connection. Different local ports allow separate connections to
the same peer. The guest uses
[`net.take_grants` and `net.claim_grant`](../../docs/reference/net.md#independent-native-grants)
to access its table and manages readiness explicitly. The launcher passes the
checked sockets directly to the guest. Use `--clock` for interruptible
readiness waits and `--parallel-io --threads N` for supported native task
groups. The session timeout covers the guest process. This mode does not
relay stdio or combine with the pipe-based network modes.


On Windows, use `--network --shared-socket MODE --peer PEER` and add up to
seven `--grant-shared PEER` arguments. The supervisor uses `socket.share(pid)`
for each socket, with the launcher as the target process. Send the records
on the launcher's stdin in grant order, prefix each with its unsigned
two-byte little-endian length, and close stdin. Use `blocking` or
`nonblocking` for the shared sockets' original mode. The launcher duplicates
the validated sockets into the guest and restores that mode on exit.
