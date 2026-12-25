# What works, and its limits

This list goes by area and names the limit beside each capability. It was moved
here from the roadmap on 2026-12-25 and describes the state of the
[#290 qualification](qualification-290.md); the section on later work names what
came after it. The [readiness checks](production-readiness.md) say how each
claim is tested.

## By area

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
  `process.Children` runs several programs at once.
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
- `crank check --watch` (#324), and an editor server that answers from the store of
  checked modules (#327, #333).
- Owners can be replaced in locals and taken out of fields, and `defer` works on
  storage owners (#329, #337).
- `applications/formatter` and `applications/build_tool` are written in Crank (#328).
