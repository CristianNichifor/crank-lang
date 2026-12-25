# Run a program on each target

The commands below start at the root of a checkout. With an installed toolchain, write
`crank` for `./crank`.

## Interpreter and native code

From the repository root, with Python installed:

```sh
./crank run examples/telemetry.crk
```

Native compilation requires Clang; Clang Wasm also requires `wasm-ld`, and the
included Wasm runners use Node:

```sh
./crank build examples/telemetry.crk --target native -o outputs/telemetry
./outputs/telemetry/program
./crank verify
```

## SIMD

Hosted native builds on x86-64 and AArch64 lower supported [integer and
floating-point operations](../reference/simd-int.md#native-integer-simd)
to Clang vectors by default. Hosted core builds with `--target wasm
--wasm-backend direct` use SIMD128 when a supported operation is emitted.
Use `--scalar` for portable lane lowering.

```sh
./crank build benchmarks/simd-int/main.crk --target native -o outputs/simd-int
```

## Wasm workers

For programs with parallel task groups, the experimental
[`crank run-wasm-workers`](../reference/wasm-workers.md) command runs
with one to eight Node workers. It defaults to Clang Wasm. Select Direct
Wasm with `--wasm-backend direct`. Try a shared atomic counter
and a single-winner claim. The JSON result should show `"result":0` and
`"submissions":8`. Since #267, both backends accept explicit
file and directory grants on Linux and macOS. Their eligible groups can
run file reads, writes, syncs and metadata queries. Stream grants have
separate host and deadline requirements.

```sh
./crank run-wasm-workers tools/checks/wasm_thread_probe/spawn_atomic.crk --workers 3
```

## WASI filters

For a streaming byte transform, [`crank run-wasi-filter`](wasi-held-streams.md)
builds and runs a WASI 0.2 filter. Grant stdin and stdout explicitly or use
`--preopen-files IN_DIR INPUT OUT_DIR OUTPUT` with trusted directories,
a regular input file and a new output name. The transform receives only bytes.
Both Wasm backends support this command with the optional Wasmtime Python bindings.

## Memory limit

Bound live heap bytes on any backend with `--memory-limit`; an allocation past
it fails with `mem.Error.OutOfMemory`, and on Wasm it also sizes linear memory
(see [SPEC.md](../../SPEC.md#memory-limit)):

```sh
./crank run examples/telemetry.crk --backend native --memory-limit 64MiB
```

See the [compiler guide](compiler-guide.md) for toolchain details and more examples.

## Network programs

For hosted applications, start with the [HTTP client and server library](../reference/http-exchange.md)
or the [concurrent service example](../../applications/crank_http/README.md).
The host can grant [TCP reconnects](../reference/tcp-client.md),
[UDP datagrams](../reference/udp.md) or [a DNS lookup](../reference/dns.md).
A lookup returns addresses without permission to connect. POSIX hosts can
enable [outbound TLS](../../tools/connected_stream/tls.md) with an explicit CA
bundle and server name.

For TCP programs, use [`./crank-stream`](../../tools/connected_stream/README.md)
on POSIX or `python crank-stream` on Windows. The interpreter, native,
Clang Wasm and Direct Wasm backends support both the `core:io` relay and
[`core:net`](../reference/net.md) with `--network`. Both Wasm backends
use Node and the [hosted `env` imports](../../HOST-ABI.md#network-channel).
WASI Preview 1 commands can [claim one host-supplied TCP stream](../../tools/wasi_socket/README.md)
with `--wasi --wasi-socket` and `net.take`. For one guest-initiated dial
or accept, build with `--wasi --wasi-requests` and provide an exact endpoint
grant to the Wasmtime host.

- **One connection.** Use `net.take` for a preconnected stream. The host can
  connect to an exact numeric peer, select it through a [pinned name](../../tools/connected_stream/names.md)
  or use a socket passed by the supervisor. [Guest requests](../../tools/connected_stream/guest-endpoints.md)
  let a program dial or accept once under an exact endpoint grant.
- **Several connections in one guest.** Use [ordered batches](../reference/net.md#ordered-batches)
  and grant each additional peer with `--also-peer`. The guest keeps its
  state across two to eight successive connections.
- **One guest per client.** Pass a listening socket with `--fd` on POSIX
  or `--shared-socket` on Windows. Add [`--next-peer`](../../tools/connected_stream/README.md#accept-in-order)
  for each additional client. Serve up to eight guests in order or add
  `--parallel-peers` to admit the full list before running them concurrently.
  On POSIX and Windows, [`--poll-peers`](../../tools/connected_stream/README.md#multiplex-guest-pipes-and-sockets)
  handles the admitted guests’ pipes and sockets on one event loop.
  [`--peer-workers N`](../../tools/connected_stream/README.md#start-guests-as-peers-arrive)
  starts guests as peers arrive, with up to 32 ordered grants and at most
  eight active guests.

A `network` permission alone never opens a socket.
For fixed-size messages, [`net.read_exact` and `net.write_all`](../reference/net.md)
report how many bytes transferred even when a call fails.
