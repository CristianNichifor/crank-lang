# Preconnected streams

An interpreter or hosted native program can claim one preconnected byte
stream with `net.take(move system)`. The host must explicitly grant it, for
example with [crank-stream --network](../../tools/connected_stream/README.md).
A permissions table must allow `network`. Programs cannot dial, listen or
resolve names through this API. Both Wasm backends reject the import.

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
