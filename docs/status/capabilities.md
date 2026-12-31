# What works, and its limits

The [qualification section](#at-the-290-qualification) records capabilities from the [#290 qualification](qualification-290.md).
The [later changes](#since-290) are a summary through #371 (`ff42617a3`). The
[readiness checks](production-readiness.md) link the qualification matrix and the tests
for later work.

## Tasks by host

These results cover individual checks through #427. **Ran** means the
named case executed. **Refused** identifies a specific diagnostic or
runtime refusal. **Unmeasured** means the cited checks establish no result.
A dash marks a native executable outside a Wasm engine's scope.
The OS columns use native builds unless the row names Wasm. Engine
columns identify the runtime independently of the OS.

| Task | Linux | macOS | Windows | Node | Wasmtime |
| --- | --- | --- | --- | --- | --- |
| [Task file I/O](../design/threads-and-task-io.md#parallel-file-io) | [Ran mixed groups and alias fallback][mixed] | [Ran mixed groups and alias fallback][mixed] | [Ran reads and hard-link fallback][winreads] | [Ran worker read cancellation][workers] | [Unmeasured for workers][worker-host] |
| [Serve with `core:server`](../reference/server.md) | [Ran 10,000 slots][capacity] | [Ran 10,000 slots][capacity] (experimental) | [Refused, NoBackend][server] | [Refused, NoBackend][server] | [Refused, WASI E209][server] |
| [SQLite store](../../applications/sqlite_store/README.md) | [Ran 10× input under 24 MiB][stream] | [Ran 29 store and index tests on ARM64][sqlite] | [Ran the C probe and 30 native application tests on x64][sqlite-host] | [Refused, C inputs E212][inputs] | [Refused, C inputs E212][inputs] |
| [File-backed Wasm](../../tests/test_kv.py) | Ran KV on Node | [Ran KV with Node addon][mac] | [Ran KV with Node addon][windows] | Ran Direct and Clang KV | [Ran WASI file cases on Linux][wasi] |
| [Build and run native commands after moving the installation][install] | Ran via PATH | Ran via PATH | Ran via Python | — | — |

The [#398 CI runs](production-readiness.md#ci-coverage-for-398) cover
file groups and Wasm files. The [Windows probe list][windows] separates
Node grants from native reads. The [#388 reports](production-readiness.md#ci-coverage-for-388)
record the relocated launcher tests. The [#407 server trial][capacity]
measured occupied loopback slots and client replacement. Sustained service
capacity remains unmeasured.

Since that matrix, the [Windows trial](../reference/server.md#windows-trial)
has added an explicit opt-in for native `core:server`. The default refusal
still applies. The 512-place limit bounds the `WSAPoll` table. Windows
capacity remains unmeasured.

The [#419 macOS SQLite job][sqlite] passed all 29 native tests without
skips. The [#420 Windows x64 probe][winsqlite] verified all 19 SQLite
imports used by the wrapper and passed the store, error handling and
documentation index SQL checks. The [standalone C program](../../tests/support/winsqlite3-probe.c)
used the SDK's SQLite 3.51.1 header and loaded SQLite 3.53.4 from
`System32\winsqlite3.dll`. The [#427 Windows x64 job][sqlite-host] then built the
Crank store and documentation index using SDK 10.0.26100.0. All 30 selected
application tests passed without skips. The Unix sanitizer case runs separately.
E212 occurs at build time, before either Wasm engine runs.

[mixed]: ../../tests/test_parallel_io.py
[winreads]: ../../tests/test_task_file_windows_identity.py
[workers]: ../../tests/test_wasm_worker_io_cancel.py
[worker-host]: ../reference/wasm-workers.md
[capacity]: https://github.com/CristianNichifor/crank-lang/actions/runs/52198768572
[server]: ../../tests/test_server_hosts.py
[stream]: https://github.com/CristianNichifor/crank-lang/actions/runs/52133579299
[sqlite]: https://github.com/CristianNichifor/crank-lang/actions/runs/52283013852
[winsqlite]: https://github.com/CristianNichifor/crank-lang/actions/runs/52288595381
[sqlite-host]: https://github.com/CristianNichifor/crank-lang/actions/runs/52321877963
[inputs]: ../../tests/test_c_inputs.py
[mac]: ../../.github/workflows/platforms-macos.yml
[windows]: ../../scripts/ci_windows_focus.py
[wasi]: ../../scripts/check_wasmtime.py
[install]: ../../tests/test_local_install.py

## At the #290 qualification

- [Explicit SIMD](../../SPEC.md#explicit-simd) supports 128-bit and 256-bit
  vectors. Both use 16-byte alignment. [Checked loads and stores](../reference/simd-slice.md)
  work at any element offset.
- [Native SIMD](../reference/simd-int.md) is enabled for hosted x86-64
  and AArch64 builds. Hosted core Direct Wasm uses SIMD128 for supported
  operations. Use `--scalar` for portable lowering. The
  [Wasm profiler](../../tools/profiling/simd_pricing_probe/pricing.md) defaults
  to `simd-v2` and retains `simd-v1` for historical comparisons.
- [Borrowed dispatch](../reference/borrowed-dispatch.md) supports
  `ref dyn Trait` and `mut dyn Trait` on all four backends. Both views can
  be bound to [explicitly typed locals](../../tests/pass/dyn-local.crk) through
  their last use. They support inherited defaults,
  [typed errors](../../tests/pass/dyn-fallible.crk) and [nested records](../../tests/pass/dyn-nested-record.crk)
  with public scalar leaves as method arguments. Methods can also return
  independent plain records. Shared methods can [lend scalar references
  and slices](../../tests/pass/dyn-loan.crk). Views support [shared upcasts](../../tests/pass/dyn-upcast.crk),
  [multiple receivers](../../tests/pass/dyn-multiple.crk) and
  [exclusive reborrows](../../tests/fixtures/dyn-mut-return.crk). The
  `--borrowed-dispatch` build option also supports nested record arguments,
  plain record results, and checked shared reference results.
- Concrete records and enums can [derive ordering](../../tests/pass/traits-derived-order.crk).
  So can [generic records](../../tests/pass/traits-derived-generic-order.crk)
  and generic enums with suitable field bounds and an `Equal` implementation.
  Both can derive `Equal` and `Hash`. There are also
  [field-derived hashing](../reference/derived-hash.md),
  [streaming descriptions](../reference/derived-describe.md),
  [concrete associated types](../reference/iteration.md) and
  [trait bounds on records and enums](../reference/generic-data-contract.md).
  The [borrow checker](../reference/stored-views.md) can prove more slices
  disjoint using arithmetic on immutable bounds. Records may
  borrow from multiple disjoint mutable slice parameters.
- [Wasm workers](../reference/wasm-workers.md) run eligible groups with
  up to eight Node workers alongside the caller. Clang remains the default.
  Both accept granted file and stream groups, scalar floats and flat records.
  Shared cells support integers, booleans and [floating-point bit patterns](../../tests/pass/atomic-float.crk).
  Directory grants require a held directory on Linux or a trusted Node
  adapter on macOS and Windows. [Guest TCP requests](../reference/wasm-workers.md#guest-tcp-requests)
  support an exact dial or accept and ordered batches on both runners.
- Hosted Linux, macOS and Windows builds can opt into [parallel reads](../reference/function-effects.md)
  for eligible groups of two to eight distinct stable regular files. A separate
  [deadline option](../design/threads-and-task-io.md) bounds waits for
  eligible single-task reads from an exclusively held pipe. A build
  can combine the options for a [group with one deadline](../../tests/fixtures/task-file-deadline-group.crk).
  The deadline also applies to eligible positioned reads. A separate
  [guarded write option](../design/threads-and-task-io.md#guarded-writes)
  requires stable files and independent storage budgets.
  `--parallel-io` schedules 2–32 independent reads, positioned reads,
  writes and syncs together. Since #267, native `--parallel-io` also
  schedules split TCP receive and send with independent files and compute.
  On native builds, [independent socket grants](../reference/net.md)
  can suspend a single read or write as well as an exact transfer. The
  [macOS grant suite](https://github.com/CristianNichifor/crank-lang/actions/runs/50870688832/job/157016440630)
  passed all nine cases on Darwin at `69a976c9`.
  The compiler reports eligible spawns in `crank effects`. Arbitrary
  blocking calls still occupy a thread.
- [Scoped native teams](../../tools/checks/native_team/README.md) let C11 hosts on
  POSIX and Windows submit bounded batches to a Crank export, cancel
  unclaimed jobs and join in input order.
- [Bounded channels](../reference/sync.md) support one to eight senders
  and one to eight receivers. Messages can be integers, floats, booleans,
  a four-field `sync.Record` of those types or fixed-width blocks of one
  scalar type. Each endpoint owns a separate lease. The caller supplies capacity and storage.
  A full or empty channel returns a checked error without blocking.
- [TCP streams](../../tools/connected_stream/README.md) require explicit grants.
  Windows and POSIX support outbound connections, inherited connections and
  listeners. The host can shut down TCP writes after a bounded request
  while continuing to receive. `io.read_exact` reports progress on short
  input and errors. All four backends can claim a preconnected stream
  with `core:net` and an explicit `--network` grant. The [Wasm host](../../HOST-ABI.md#network-channel)
  uses synchronous `env` imports. WASI Preview 1 commands can
  [claim a preconnected stream or request one dial or accept](../../tools/wasi_socket/README.md). On POSIX and Windows [guest requests](../reference/net.md)
  can dial or accept once, or work through two to eight ordered grants
  with one live connection. A mismatched client ends the attempt.
  An inherited or shared listener can also serve up to eight granted
  peers with a fresh guest per connection.
  `--parallel-peers` runs them concurrently after ordered admission.
  On POSIX and Windows, `--poll-peers` multiplexes the same streams and guest pipes on one loop.
  [Streaming admission](../../tools/connected_stream/README.md#start-guests-as-peers-arrive)
  starts guests on arrival with 1–8 workers and up to 32 grants.
  On Linux, [file tasks on a TCP stream](../../tools/connected_stream/README.md#file-tasks-on-a-tcp-stream)
  use a private scratch directory per guest with `--scratch-files`.
- [Process capture](../reference/process.md) supports Windows and POSIX
  on native and interpreter targets. `process.run_limited` bounds retained
  output per stream. `process.run_timeout` also bounds the wait for the direct
  child. On Linux, it also bounds temporary file contents for limits
  below the maximum `usize`. Linux `run_group_timeout` can terminate the
  original process group. Cleanup can take longer and helpers can leave the group.
- [JSON Lines](../reference/json-children.md#reading-json-lines-in-bounded-space)
  handles chunked input within a caller-supplied line buffer.
  [Decimal parsing](../reference/error-context.md) can report the byte
  that caused a failure. The [UTF-8 stream validator](../reference/utf8.md#validate-a-stream-and-count-scalar-values)
  handles split code points. [Ordered map removal](../reference/map.md#removal)
  preserves the iteration order of surviving entries.
  [Configuration errors](../../examples/config-location.crk) carry a line and byte column
  in caller-owned storage. [Regex replacement](../reference/regex.md) can
  use caller-supplied slots to bound the number of substitutions.
- [WASI filters](../guides/wasi-held-streams.md) transform bounded byte
  streams on both Wasm backends. The runner accepts explicit stdin and
  stdout grants or a pair of files under preopened directories.
- [Native test coverage](../../tests/test_native_coverage.py) reports emitted
  statement lines with `--backend native --native-coverage`. Branch coverage
  remains available through the interpreter.
- [Direct Wasm release builds](../guides/compiler-guide.md) can opt into
  `--reuse-direct` in a trusted, single-writer output directory. The compiler
  still checks the program before reusing matching artifacts.
- Direct Wasm emits DWARF lexical scopes for nested blocks and tracks
  changes to outer locals across those blocks. The debugger can locate
  frame-backed scalars, eligible record parameters and locals, and selected
  aliases, and also eligible tagged enums, fixed arrays and
  stable aliases of mutable slice elements.
  See [debug data](../../HOST-ABI.md#debug-data) for lifetime restrictions.

## Since #290

- [Errors that carry data](../design/error-data-design.md), up to 8 bytes (#331).
- [Several programs at once](../reference/process.md#several-programs-at-once)
  with `process.Children` (#332).
- A type with a cleanup may keep a [private C pointer](../design/c-handles-design.md) (#335).
- [Incremental build watch](../guides/compiler-guide.md#build-on-every-save)
  on hosted Linux supports executables and shared libraries. Eligible
  modules can be reused with explicit and pinned C providers.
- Linux regular file deadlines can bound retries after a cache miss on
  supporting filesystems. [I/O limits](../design/threads-and-task-io.md)
  still apply to calls already in progress.
- `crank check --watch` (#324), and an editor server that answers from the store of
  checked modules (#327, #333).
- Owners can be replaced in locals and taken out of fields, and `defer` works on
  storage owners (#329, #337).
- `applications/formatter` and `applications/build_tool` are written in Crank (#328).
- [Reference fields](../reference/stored-views.md#reference-fields) hold a
  read-only `ref T` and require an explicit `ref place` initializer (#355).
  [Generic records](../reference/stored-views.md#generic-reference-fields)
  also support shared fields under the same lifetime rules. Calls can lend distinct fields beside reference fields
  while keeping the referents pinned (#366). A local read-only slice view can
  be reassigned, with every possible source still borrowed through its last use (#366).
- A named error result must be read (E151). `let _ =` explicitly discards it
  where the type permits that. `for` and `==` use the traits declared in
  `base:iter` and `base:equal`, even in projects that declare traits with those
  same names (#367, #368). See the [migration guide](../guides/migration.md).
- [`core:listener`](../reference/listener.md) serves up to eight clients in a
  native program started with `crank-stream --listen` (#345). [`core:server`](../reference/server.md) can reserve
  up to 1,000,000 places from an explicit launcher grant on one native Linux
  thread. The host limits how many can be occupied. The [HTTP service](../../applications/http_service/README.md)
  uses it to serve pipelined requests backed by a persistent store (#370). Its
  store holds up to 500 items and its shared request and response buffer budget
  is 32 MiB, with room for one small acknowledgement per client after a change.
- The experimental [TLS client](../reference/tls.md) needs native Linux and
  system OpenSSL 3. [`https_get`](../../applications/https_get/README.md) uses
  a granted connection to a numeric address, a server name and explicit trust
  roots to fetch one HTTP/1.1 response (#371).
