# Running a Crank byte filter on borrowed WASI streams

Use `crank run-wasi-filter` to compile a Crank byte transform and run it
over explicitly granted standard streams or files. The command builds temporary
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

Standard streams require both `--allow-stdin` and `--allow-stdout`. Omitting either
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

In this mode the CLI inherits stdin and stdout. A parent can attach an already connected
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

## Filtering files from the command line

Use `--preopen-files IN_DIR INPUT OUT_DIR OUTPUT` with two trusted directory
paths and a single filename in each. For example, from the repository root
in a POSIX shell, run

```sh
work=$(mktemp -d)
mkdir "$work/in" "$work/out"
printf 'Hello' > "$work/in/message"
./crank run-wasi-filter tests/fixtures/wasi-stream-filter.crk --limit 3 --frames 2 \
  --preopen-files "$work/in" message "$work/out" reply
cat "$work/out/reply"
```

The output is `HELLO`. The host grants its WASI adapter read-only access to
the input directory and mutable access to the output directory. The adapter
opens a regular input without following a final symlink and creates a new
output exclusively. Reusing an existing output name fails. The adapter checks
the input with WASI `stat-at` before opening it, so a FIFO cannot stall setup
waiting for a writer. It checks the opened descriptor again before creating
the output. Keep the directory stable during setup. A racing replacement
with a special file can still block the open past the deadline.

File mode excludes `--allow-stdin` and `--allow-stdout`. By default the WASI
context inherits neither stream. The transform still receives only file bytes. Missing preopens
or unsupported interfaces fail without fallback. The deadline runs from
directory lookup through flush. A failure can leave an empty or partial
output. A successful transfer can stop at the byte budget before EOF.
Check the progress report on stderr for the terminal status.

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

## Filtering files in a host with explicit preopens

The internal [file adapter](../../crank_lang/tooling/wasm_preopen_streams.py)
accepts exact WASI 0.2 guest directory labels. Run this Python example from
the repository root with Wasmtime 51.0.0. It grants two temporary directories
and inherits no standard streams.

```python
from pathlib import Path
from tempfile import TemporaryDirectory
import wasmtime
from wasmtime import component
from crank_lang.tooling.wasm_held_streams import build_filter, Progress
from crank_lang.tooling.wasm_preopen_streams import PreopenedFilter

binary = build_filter("tests/fixtures/wasi-stream-filter.crk")
options = wasmtime.Config()
options.consume_fuel = True
engine = wasmtime.Engine(options)
linker = component.Linker(engine)
linker.add_wasip2()
with TemporaryDirectory() as src, TemporaryDirectory() as dst, wasmtime.Store(engine) as store:
    Path(src, "message").write_bytes(b"hello")
    config = wasmtime.WasiConfig()
    config.preopen_dir(src, "source", False)
    config.preopen_dir(dst, "target", True)
    store.set_wasi(config)
    store.set_fuel(20_000_000)
    adapter = PreopenedFilter(engine, linker, store, binary)
    progress = adapter.transfer(input_dir="source", input_name="message",
                                output_dir="target", output_name="reply",
                                limit=4096, timeout_ms=5000)
    assert progress == Progress(5, 5, "eof")
    assert Path(dst, "reply").read_bytes() == b"HELLO"
```

Reuse one adapter for sequential calls in a store. Each call looks up both
labels anew and requires exactly one match for each. Supply trusted directories
and a single filename per side. The adapter opens an existing regular input
without following a final symlink and creates a new output exclusively.
The transform still sees only bytes. Missing WASI interfaces fail at linking.
There is no fallback to host paths or standard streams.

The preopen list including strings and padding must fit in 65528 bytes.
The adapter releases stream, file and directory owners in reverse order
on return or failure. Dispose of the store after a trap, which can retain
a borrow. The store's fuel budget is shared across calls. A setup failure
from the filesystem raises `FileStreamError` with the WASI error code.

For a cancellable binary, pass a live `cancel` pollable as described below.
The adapter checks the deadline and cancellation before each filesystem
operation and before transfer. One timeout spans directory lookup through
the final flush. Compilation, instantiation and cleanup are outside this
budget. A stop before output creation leaves the destination untouched.
Once created, the file remains even after failure and may be empty or
partial. A stop during setup reports zero consumed and accepted bytes.

## Cancelling a transfer

For file mode, a supervisor can give the command a dedicated control pipe
as stdin and add `--cancel-stdin`. Keep the pipe open and empty while work
continues. Write one byte or close the pipe to request cancellation.
For example, the following command supplies immediate EOF on stdin.

```sh
./crank run-wasi-filter tests/fixtures/wasi-stream-filter.crk --limit 3 --frames 2 \
  --preopen-files "$work/in" message "$work/out" second --cancel-stdin </dev/null
```

The host subscribes to WASI stdin readiness and retains the subscription
through file setup, reads, writes and flushes. The provider may buffer control
bytes. Never share that pipe with other consumers. The filter cannot read
the control stream. On exit the host drops the pollable before its source.
Cancellation takes effect when the provider reports readiness. A short
transfer can finish first. A cancelled command exits with status 1 and
reports `cancelled` with its progress on stderr. For preopened files the
host confirms the accepted prefix has flushed before releasing the file.
It sends no further bytes. If that confirmation fails or reaches the original
deadline, the host reports the failure or `deadline` instead. A created file
stays in place in all cases.

An embedding can build the adapter with `build_filter(source, cancellable=True)`
and pass `cancel=pollable` to `transfer` or `steps`. Supply a WASI pollable
from the same store and keep its owner alive throughout the transfer.
The adapter borrows it for each component call, including after backpressure.
The Crank transform receives only bytes.

With `drain_on_cancel=True`, a blocked confirmation also yields
`would-block` from `steps`. Resume the same iterator to confirm the
accepted prefix under the original deadline. Only the output is borrowed
during confirmation. The synchronous `transfer` method handles retries
internally.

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

Only standard stream mode writes transformed bytes to stdout. On a completed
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
