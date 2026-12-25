# Run a Crank WASI command with a TCP connection

This reference host runs trusted Crank modules with Python Wasmtime 51.
Use the bindings pinned in [the CI requirements](../../scripts/ci_requirements.txt).
Both Wasm backends support preconnected streams and guest requests. Choose one mode at build time and give the
host a matching grant when running the command.

## Preconnected stream

From the repository root, build a command that claims one stream with
`net.take`. Either `direct` or `clang` works.

```sh
./crank build tests/fixtures/stream-net.crk -o outputs/echo --target wasm --wasi --wasi-socket --wasm-backend direct
python3 -m tools.wasi_socket.run outputs/echo/module.wasm --connect --peer 127.0.0.1:8000
```

Start a TCP listener on that endpoint first. It receives `ready` and a
newline, then an echo of the bytes it sends. Half-close the listener's
accepted connection for writing to receive the final `done` line and EOF.
Connection setup defaults to ten seconds.

A POSIX supervisor can instead pass an already connected, blocking TCP
socket with `--connected-fd N --peer ADDRESS:PORT` and `pass_fds=(N,)`.
N must be at least 3. Close the supervisor's copy when handing off the
connection if the peer needs to observe EOF when the child exits. Both
modes check the actual remote address against the numeric peer grant.
IPv6 uses bracketed addresses. There is no name lookup or fallback peer.

The guest sees descriptor 3 regardless of the host descriptor number.

## Guest dial or accept

Build a command with `--wasi --wasi-requests` for `net.dial` or
`net.accept_once`. The host checks a single request on descriptor 4 before
opening any connection. The guest cannot change the approved endpoints
or direction. Preview 1 has no general connect operation. The Crank host
handles setup, acknowledges it, then transfers data over the same channel.
These command modules require a host supporting the Crank request protocol.

Save the [client example](../connected_stream/guest-endpoints.md) as
`client.crk`. Start a service on port 8080 to receive its four bytes, then run

```sh
./crank build client.crk -o outputs/client --target wasm --wasi --wasi-requests --wasm-backend clang
python3 -m tools.wasi_socket.run outputs/client/module.wasm --guest-dial --peer 127.0.0.1:8080
```

For a server using `net.accept_once`, specify the exact listener address
and the client's permitted **source** address and port. The client must
bind that source port before connecting. Only the first peer is checked.

```sh
./crank build server.crk -o outputs/server --target wasm --wasi --wasi-requests --wasm-backend direct
python3 -m tools.wasi_socket.run outputs/server/module.wasm --guest-listen 127.0.0.1:8080 --peer 127.0.0.1:9000
```

The runner returns the guest exit code, including when a guest handles
a setup error. A mismatched request gives `ConnectionNotGranted`, a setup timeout
gives `TimedOut` and other setup failures can give `ConnectionOpenFailed`.
Use `--timeout SECONDS` for connection setup (default 10, maximum 86400).
Application transfers with a live monotonic deadline use socket readiness
and nonblocking I/O. Other transfers block. Use a supervising process to
limit total runtime. An embedder supplying a connected socket to the
Python runner must give the guest exclusive access during execution.

## Ordered guest requests

Build with `--wasi --wasi-batch` to use `net.batch` on descriptor 5.
Supply two to eight ordered peer grants. For example, with a guest that
dials each peer in sequence:

```sh
./crank build client.crk -o outputs/client --target wasm --wasi --wasi-batch
python3 -m tools.wasi_socket.run outputs/client/module.wasm --guest-dial --peer 127.0.0.1:8080 --also-peer 127.0.0.1:8081
```

With `--guest-listen LOCAL`, the runner keeps one listener at the exact
local address and verifies each client's source endpoint against the next
grant. The guest closes each connection with `net.disconnect` before
requesting another. One `--timeout` budget bounds all socket operations
in the batch. A failed operation closes the batch immediately. Guest
exit also releases any remaining sockets.

## Independent preconnected sockets

Build with `--wasi --wasi-grants` to use `net.take_grants`. A POSIX
supervisor passes two to eight distinct blocking TCP sockets with
`pass_fds`. Specify the first as `--connected-fd N --peer ADDRESS:PORT`
and each additional one as `--grant-fd FD,ADDRESS:PORT`. Every peer must
match before the guest starts. Close the supervisor's copies on handoff
if the guest needs to signal EOF by closing a slot.

The Python embedder can call `run(module, grants=[first, second])` with
exclusive use of approved blocking TCP sockets. It retains its originals.
The guest sees nonblocking slots in argument order and can poll all of
them at once with `net.wait_grants`. This is a single-threaded adapter.
A direct call waiting for one connection occupies the guest until it
returns. Use readiness masks for multiple peers and supply deadlines for
[resumable transfers](../../tests/fixtures/wasi-grants-resume.crk).

## Host limits

The socket modes require a descriptor table without WASI filesystem access.
The host supplies Preview 1 socket operations, socket polling and clocks
through the Wasmtime linker. There are no preopened directories.
Standard input, output and error are inherited separately. This runner
does not implement a general WASI descriptor table or isolate arbitrary
modules. See [the TCP reference](../../docs/reference/net.md).
