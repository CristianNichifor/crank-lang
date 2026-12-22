# Reconnecting a TCP client

Use `core:tcp` for repeated exchanges with one numeric peer. Give each
connection its own slot in a [network batch](net.md#ordered-batches).
The [loopback client](../../tests/fixtures/tcp-reconnect.crk) expects a
server that sends two bytes on the first connection and one on the second,
then shuts down its write side on each and reads back the echoed bytes.

```sh
./crank-stream tests/fixtures/tcp-reconnect.crk --network --backend native \
    --guest-dial --peer 127.0.0.1:8001 --also-peer 127.0.0.1:8001 \
    --dial-retries 2 --timeout 15
```

If the project declares permissions, grant `network`. Parse the endpoint
with `net_address.parse_endpoint` before calling
`tcp.connect(move system, peer)`. This consumes the host and opens the first
connection. Keep the resulting `tcp.Client` mutable. It owns the batch and
stores the original destination privately.

- Use `tcp.write_all(mut client, bytes, mut sent)` and
  `tcp.read_exact(mut client, mut bytes, mut received)` for as many frames
  as needed on the same connection. Each resets its `usize` counter, then
  advances it after each successful transfer. A short frame ending in EOF
  returns `net.Error.UnexpectedEof` with the received prefix intact.
- Call `tcp.reconnect(mut client)` to disconnect and dial the stored peer
  through the next slot. The launcher checks the whole grant again.
  An exhausted batch or a different destination ends the session.
- Finish with `try tcp.close(move client)` to await confirmation of the
  last disconnect and release all unused grants. On failure of a transfer
  or reconnect, use `tcp.discard(move client)` to release the channel.
  If acknowledgement is optional, arrange `defer tcp.discard(move client)`
  immediately after connecting instead. Never consume a client twice.

## Retry and time limits

On POSIX and Windows, `crank-stream` supports the interpreter, native and
both hosted Wasm engines. Supply two to eight slots. By default a refused
connection ends the batch. With `--dial-retries N` each batch dial gets
up to N extra attempts (0 to 7) after connection refusal, starting with
a 10 ms pause and doubling it after each further refusal. Every attempt
uses the same exact numeric grant. One `--timeout` in seconds covers all
slots, delays, transfers and shutdown. Expiry can terminate the guest
before a typed error arrives.

Permission failures, timeouts and transfer errors never trigger a retry.
A failed write may have reached the server beyond the acknowledged count.
The client never resends data on reconnect.

The client uses the existing batch protocol, also available with WASI
Preview 1 `--wasi-batch`. The retry option belongs to `crank-stream`
only. Ordinary WASI, freestanding Wasm and component builds reject
`core:net` with E209.
