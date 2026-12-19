# Running a Crank byte filter on borrowed WASI streams

Use `crank run-wasi-filter` to compile a Crank byte transform and run it
over explicitly granted standard streams. The command builds temporary
WebAssembly artifacts and runs them as WASI 0.2 components with Wasmtime.
Install the optional Python bindings in the environment that runs Crank.
The tested version is 51.0.0.

```sh
python3 -m pip install wasmtime==51.0.0
printf 'Hello' | ./crank run-wasi-filter tests/fixtures/wasi-stream-filter.crk --allow-stdin --allow-stdout --limit 5
```

The [sample](../../tests/fixtures/wasi-stream-filter.crk) produces `HELLO` on
stdout and a JSON progress report on stderr. Replace the filename with a
Crank library exporting `export extern "C" fn transform(byte: u8) -> u8`.
The default backend is Direct Wasm. Select Clang Wasm with
`--wasm-backend clang`. The two backends use the same stream protocol.

Both `--allow-stdin` and `--allow-stdout` are required. Omitting either
stops the command before compilation or input consumption. Supply a
trusted local source file. The compiler runs with its ordinary project
access and receives no stream input.

## Authority and ownership

The [host](../../crank_lang/tooling/wasm_held_streams.py) builds the library with
`--component`, checks its manifest and embeds its import-free core module
in the input component. The library has separate linear memory. It receives
one byte at a time in input order once the frame is complete or reaches EOF.
The transform runs in a separate call after the read drops its subscriptions
and returns its stream and cancellation borrows. No handle or guest pointer
crosses that boundary.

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

## Embedding

The Python adapter in `crank_lang.tooling.wasm_held_streams` is internal.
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
ready. It retains a partially read frame, the unaccepted output suffix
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
- On Linux, give the command exclusive use of the stdout pipe or FIFO.
  Before forwarding each frame, the host waits for pipe write readiness
  under the same deadline. A full pipe can therefore stop the transfer
  with `deadline` before the pending frame is accepted. A disconnected
  reader detected during this wait gives `closed`. The host leaves the
  shared descriptor flags unchanged. Other writers could consume the
  available space between the readiness check and the write. This pipe
  check does not apply to sockets or regular files.
- `consumed` counts all input bytes and `accepted` counts all bytes accepted
  by the output provider. Only `complete` or `eof` with matching counts succeeds.
  An output failure can follow a partial or unconfirmed write. The host
  never retries the whole frame. A trap can terminate the call without
  returning progress.

## Exit status and diagnostics

The command writes only transformed bytes to stdout. On a completed
transfer it reports progress on stderr, for example
`{"consumed": 5, "accepted": 5, "status": "complete"}`.

- Exit 0 means the host confirmed all writes.
- Exit 1 covers a deadline, stream failure, invalid bound, compilation
  error, missing dependency or trap. A failed transfer can still have
  produced bytes. Read the reported counts before deciding whether to
  retry. Compilation errors and traps can yield a diagnostic alone.
- Exit 2 means the command line was incomplete or malformed, including
  a missing stream grant.

The filter gains no filesystem, socket or process imports. Ordinary
`crank build --component` rules stay unchanged.
