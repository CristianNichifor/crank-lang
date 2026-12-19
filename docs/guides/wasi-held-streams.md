# Running a Crank byte filter on borrowed WASI streams

This private integration probe runs one bounded request through an exported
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
The CLI cannot bind, resolve, accept or connect. Give the CLI only one
request because the standard input provider can buffer unread data. Use the
Python API to keep the same resource owners for repeated calls.

For an embedding, pass the bytes from `build_filter(source)` to
`HeldFilter(engine, linker, store, binary)` with a configured WASI 0.2
linker. Call `transfer(source, destination, limit, timeout_ms)` with live
input and output resources from the same store. The caller retains both
owners and must keep them exclusively available for the call. The API
assumes a trusted host and adapter. The CLI sets a 20-million-unit Wasmtime
fuel budget. An embedding supplies its own execution limits.

## Progress and bounds

- The limit is 1 through 4096 bytes. Input stops at the limit or EOF. A short
  final frame is transformed and sent. Other input errors suppress the reply.
- The timeout is 1 through 60000 ms and defaults to 5000. The output stage
  receives the remaining time after input and transformation. The timeout
  governs polling and cannot interrupt a running host call or Crank function.
- `consumed` counts input bytes and `accepted` counts bytes accepted by the
  output provider. Only `complete` or `eof` with matching counts succeeds.
  An output failure can follow a partial or unconfirmed write. The probe
  never retries the whole frame. A trap can terminate the call without
  returning progress.

This experiment leaves the production compiler's component import rules
unchanged. It does not expose a general network API to Crank.
