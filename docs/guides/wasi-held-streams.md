# Running a Crank byte filter on borrowed WASI streams

This private integration probe runs bounded frames through an exported
Crank function. The caller supplies the input and output streams. Neither
transfer component imports sockets, standard streams or filesystem access.

With the Wasmtime Python bindings installed, run from the repository root.

```sh
printf 'Hello' | python3 -m tools.checks.wasm_held_streams tests/fixtures/wasi-stream-filter.crk --limit 5
```

The [sample](../../tests/fixtures/wasi-stream-filter.crk) produces `HELLO` on
stdout and a JSON progress report on stderr. Replace the filename with a
Crank library exporting `export extern "C" fn transform(byte: u8) -> u8`.
The default backend is Direct Wasm. Select Clang Wasm with `--backend clang`.

## Authority and ownership

The [host](../../tools/checks/wasm_held_streams.py) builds the library with
`--component`, checks its manifest and embeds its import-free core module
in the input component. The library has separate linear memory. It receives
one byte at a time in input order after the adapter releases its stream
borrow and pollables. No handle or guest pointer crosses that boundary.

The CLI inherits stdin and stdout. A parent can attach an already connected
TCP descriptor to both, as in the [Linux test](../../tests/test_wasi_held_streams.py).
The CLI cannot bind, resolve, accept or connect. Use `--frames N` to process
up to N frames on the same connection. For example, `--frames 3 --limit 5`
processes up to 15 bytes in three replies. Send exactly five bytes before
waiting for each reply, or close the write side to end with a shorter frame.
The host confirms each flush before reading the next frame. The standard
input provider can buffer unread data, so keep the same host alive until the
last frame.

For interactive filters, use `--read-some` to flush after each nonempty
read. For example, `--read-some --limit 4096 --frames 2` replies twice even
when a peer sends one byte and waits for each reply. The limit caps the
requested bytes per read. The provider can split or combine the sender's
writes. An empty read that signals backpressure does not use up a frame.
Use the default fixed-size mode when the protocol requires exact framing.

For an embedding, pass the bytes from `build_filter(source)` to
`HeldFilter(engine, linker, store, binary)` with a configured WASI 0.2
linker. Call `transfer(source, destination, limit, timeout_ms, frames=N)` with live
input and output resources from the same store. The caller retains both
owners and must keep them exclusively available for the call. To select the
same interactive behavior, use `build_filter(source, read_some=True)`. The API
assumes a trusted host and adapter. The CLI sets a 20-million-unit Wasmtime
fuel budget for the entire session. An embedding supplies its own execution limits.

For explicit backpressure handling, call `steps` with the same arguments
and keep the returned iterator. It yields cumulative progress when a stream
reports `would-block` and once on termination. Resume that iterator when
ready. It retains a partially transformed frame, the unaccepted output suffix
or a pending flush check. An empty suffix after backpressure checks the
existing flush without replaying the write. Keep both stream owners alive
and exclusive until the iterator terminates or is closed. Closing the
iterator discards pending data. The synchronous `transfer` method backs
off for one millisecond between stalls.

## Cancelling a transfer

An embedding can build the adapter with `build_filter(source, cancellable=True)`
and pass `cancel=pollable` to `transfer` or `steps`. Supply a WASI pollable
from the same store and keep its owner alive throughout the transfer.
The adapter borrows it for each component call, including after backpressure.
The Crank transform receives only bytes.

When a poll reports cancellation alongside a timeout or stream readiness,
cancellation wins. The terminal status is `cancelled`. A partial input frame
produces no reply. On output, the accepted prefix still counts even if the
final flush is unconfirmed. Cancellation cannot interrupt a running transform
or host call. A deadline reached before entering a component still ends the
transfer with `deadline`.

## Progress and bounds

- The per-frame limit is 1 through 4096 bytes. The frame count must be
  positive and defaults to one. EOF ends the session after any short final
  frame. In interactive mode, each nonempty read counts as a complete
  frame and observing EOF needs a subsequent read. Other input failures
  suppress the incomplete reply.
- One timeout covers all frames and backpressure waits. It is 1 through
  60000 ms and defaults to 5000. It governs polling and cannot interrupt
  a running host call or Crank function.
- `consumed` counts all input bytes and `accepted` counts all bytes accepted
  by the output provider. Only `complete` or `eof` with matching counts succeeds.
  An output failure can follow a partial or unconfirmed write. The probe
  never retries the whole frame. A trap can terminate the call without
  returning progress.

This experiment leaves the production compiler's component import rules
unchanged. It does not expose a general network API to Crank.
