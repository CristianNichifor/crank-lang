# TCP connections

The interpreter and hosted native backends can obtain one `net.Connection`
from [crank-stream](../../tools/connected_stream/README.md). Use
`--network` and allow `network` if the project has a permissions table.
Both Wasm backends reject `core:net`. Numeric address parsing through
`core:net_address` works on all four backends.

| Call | Launcher grant in addition to `--network` | When TCP setup happens |
| --- | --- | --- |
| `net.take(move system)` | A preconnected stream on POSIX or Windows | The host supplies the stream before the guest claims it. |
| `net.dial(move system, peer)` | `--guest-dial --peer PEER` on POSIX | The launcher connects after verifying the request. |
| `net.accept_once(move system, local, peer)` | `--guest-listen LOCAL --peer PEER` on POSIX | The launcher binds and listens after verifying the request. The first client must match the granted source address and port. |

A POSIX supervisor can [serve up to eight peers in order](../../tools/connected_stream/README.md#accept-in-order-on-posix)
on an inherited listener. Each client gets a fresh guest process with its
own `net.take` grant. The listener stays with the host.

Each call consumes the host even on failure. For guest requests, parse
numeric endpoints with `net_address.parse_endpoint`. The launcher checks
direction, family, address bytes and nonzero port before opening a socket.
It rejects wildcard, scoped and IPv4-mapped IPv6 endpoints. Both listener
endpoints must have the same family. There is no DNS, retry or peer
authentication. See the [client and server examples](../../tools/connected_stream/guest-endpoints.md).

Missing or mismatched grants and OS permission denial give `NotGranted`.
The socket attempt has its own `--timeout` budget. Expiry gives `TimedOut`
and other socket setup failures give `OpenFailed`. The control pipes can
also report transfer errors. Failed guest setup makes the launcher exit
with status 1 even if the program handles the error.

## Transfers

Use `net.read` and `net.write` for one transfer of up to 65,536 bytes.
Use the following helpers for a fixed-size frame. They loop over short
transfers without allocating or reading beyond the supplied slice.

| Operation | Success | Failure |
| --- | --- | --- |
| `net.read_exact(mut conn, mut into, mut received)` | Fills the mutable byte slice | `net.Error.UnexpectedEof` if the stream ends early, or `net.Error.ReadFailed` |
| `net.write_all(mut conn, data, mut sent)` | Writes the byte slice to the host channel | `net.Error.WriteFailed` if a write fails or makes no progress |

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


## Temporary files with the stream relay

On Linux, [file tasks on a TCP stream](../../tools/connected_stream/README.md#file-tasks-on-a-tcp-stream)
shows a sequential task scope combining file operations and relayed
`core:io` reads and writes on all four backends. Pass `--scratch-files`
for a fresh per-session directory. The Wasm backends still use the
standard stream relay and cannot import `core:net`.
