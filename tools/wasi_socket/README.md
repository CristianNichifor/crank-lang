# Run a Crank WASI command with a TCP connection

This reference host runs trusted Crank modules with Python Wasmtime 51.
Use the bindings pinned in [the CI requirements](../../scripts/ci_requirements.txt).
From the repository root, build a command that claims one stream with
`net.take`. Either `direct` or `clang` works.

```sh
./crank build tests/fixtures/stream-net.crk -o outputs/echo --target wasm --wasi --wasi-socket --wasm-backend direct
python3 -m tools.wasi_socket.run outputs/echo/module.wasm --connect --peer 127.0.0.1:8000
```

Start a TCP listener on that endpoint first. It receives `ready` and a
newline, then an echo of the bytes it sends. Half-close the listener's
accepted connection for writing to receive the final `done` line and EOF.
The host limits connection setup to ten seconds. Transfers are blocking.
Use a supervising process to limit total runtime.

A POSIX supervisor can instead pass an already connected, blocking TCP
socket with `--connected-fd N --peer ADDRESS:PORT` and `pass_fds=(N,)`.
N must be at least 3. Close the supervisor's copy when handing off the
connection if the peer needs to observe EOF when the child exits. Both
modes check the actual remote address against the numeric peer grant.
IPv6 uses bracketed addresses. There is no name lookup or fallback peer.

The guest sees descriptor 3 regardless of the host descriptor number.
The host supplies the four Preview 1 operations used by Crank's socket
adapter through the Wasmtime linker. There are no preopened directories.
Standard input, output and error are inherited separately. This runner
does not implement a general WASI descriptor table or isolate arbitrary
modules. See [the TCP reference](../../docs/reference/net.md).
