# Production readiness checks

## Feature coverage on 2026-12-19

The table compares [#256](https://github.com/CristianNichifor/crank-lang/commit/a25ef89f)
with [#257](https://github.com/CristianNichifor/crank-lang/pull/257), merged as
`362892d2`. Run the checks below on nightly. See the
[roadmap](../../ROADMAP.md#phases-ahead) for the remaining work and the
[checklist](completeness.md) for promotion criteria.

| Capability | Merged through #256 | Added in #257 | Limit |
| --- | --- | --- | --- |
| Borrowed trait dispatch | Shared parameters with inherited methods | Shared locals checked through last use and exclusive parameters on all four backends | Exclusive views last one call. Views cannot escape. |
| Task file reads | Opt-in pairs of stable regular files on hosted Linux and macOS | Opt-in deadlines for eligible single native task reads on those hosts | Opening a file and system calls already in progress can outlast the deadline. Writes stay sequential. |
| Wasm threads | Up to two Node workers for Clang Wasm | Up to eight workers plus the caller, with shared atomic cells | Compute only. Direct Wasm has no public worker executor. |
| Channels | No bounded channel API | One sender and one receiver with caller-provided storage on all four backends | Integer and boolean payloads only. Full and empty operations return checked errors. |
| TCP | Host launcher supplies granted streams as standard I/O | Interpreter and native guests can claim one preconnected stream through `core:net` | Requires an explicit `--network` grant. No guest dial, listen or DNS. |
| SIMD | Opt-in packed arithmetic and comparisons | Native floating-point selection, extrema, absolute value and square root | Scalar defaults remain. Wasm opcode prices need review. |
| Direct Wasm debugging | Nested lexical scopes | Range variables, match payloads and nested frame-backed scalars | Aggregate and alias coverage remains incomplete. |

## Nightly additions after the #257 snapshot

- [Exclusive views](../reference/borrowed-dispatch.md) accept scalar arithmetic
  when creating or forwarding the view and when calling a method.
- [Clang Wasm workers](../reference/wasm-workers.md#passing-records-between-tasks)
  accept plain records of integers and booleans as messages and results.
  Channels still require allocation outside the worker model.
- [Exact network transfers](../reference/net.md) report partial progress on
  errors, including EOF before the requested frame is complete.
- Direct Wasm DWARF describes shared and mutable scalar parameters and
  fields of shared flat records containing numeric and boolean scalars.
  Nested records and mutable records still lack typed field locations.
- A [private Direct Wasm probe](../../tools/checks/wasm_thread_probe/README.md)
  runs recursive Crank functions on a caller and one worker. It checks
  stack isolation, typed errors, cancellation and traps without retrying
  effects. Ordinary Direct Wasm task groups still run sequentially.
- A [private channel fixture](../../tests/fixtures/sync-channel-records.crk)
  checks one record layout with no owners or views. Its concurrent stress
  test runs on native. The public channel API still takes scalar payloads.
- [WASI held streams](../guides/wasi-held-streams.md) retain partial input
  across backpressure and release stream borrows before the transform runs.
  A short frame reaches the transform only at EOF.
- The [AArch64 probe](../../tools/checks/simd_native_probe/README.md) checks
  floating-point operations, integer mask selection, subtraction and
  multiplication for each supported specialization under QEMU.
  Native hardware measurements remain open.
- macOS libc imports link through the selected SDK's libSystem stub. Five
  libc tests and two freestanding ARM64 ordering tests now run in macOS CI.
  Windows tests now cover native paths, line-ending digests and Wasm
  exports. Semantic session benchmarks can read peak memory on Windows.
  Hosted validation of these changes is pending.

## Running the checks

Run these checks at the repository root with the [CI tools](../guides/ci.md).
Each group exercises a specific contract. A skip leaves that host or tool
unverified. Run the complete compiler suite and the benchmark gates on the
same revision before promoting a change.

## Concurrency

A busy pool must make reclaimed slots available without losing a live task.
A worker that arrives after its pending ticket timed out must never run it.
The file-pair tests cover identity, fallback and cancellation in the guarded
implementation. Reads run on the caller by default. Hosted Linux and macOS
builds with `--parallel-file-reads --threads 2 --target native` can schedule
eligible read pairs. Verify refusal and alias fallback in spawn order. Writes
stay sequential. For Clang Wasm, check eight workers on groups of nine
and the single worker used for pairs. For [channels](../reference/sync.md),
verify ordered delivery after sender cleanup and checked failures on
closed, full and empty channels.

```sh
python3 -m pytest -rs tests/test_task_file_*.py tests/test_parallel_file_reads_cli.py tests/test_file_read_deadlines_cli.py tests/test_native_parallel.py tests/test_wasm_workers_cli.py
python3 tools/checks/wasm_thread_probe/run.py
python3 -m unittest discover -s tests -p 'test_task_scope.py' -k private_record_channel
./crank test tests/pass/sync-channel.crk --backend all
./crank test tests/pass/sync-channel-typed.crk --backend all
./crank test tests/pass/sync-channel-tasks.crk --backend all
```

## Borrowed dispatch

[Selected trait calls](../reference/borrowed-dispatch.md) must agree across
native, Clang Wasm and Direct Wasm. Invalid selections and escaping borrows
must fail before producing artifacts. Repeat the build option for each trait
and its fixed list of records. Shared parent methods use a single indirect caller.
Source-level `ref dyn Trait` and `mut dyn Trait` parameters work without build options. Check
that forwarding preserves the loan and that capture or task transfer fails.
Multi-method views keep a two-word layout and share one table per trait
and concrete record. Exclusive views must reject live aliases and preserve
receiver mutations after return. An immutable local `ref dyn` view must
prevent writes to its receiver through its last use. Exclusive views are
call-scoped.

```sh
python3 -m pytest -rs tests/test_borrowed_dispatch*.py tests/test_traits.py tests/test_dyn_view*.py
./crank test tests/pass/traits-method-bounds.crk --backend all
./crank test tests/pass/dyn-methods.crk --backend all
./crank test tests/pass/dyn-mutable.crk --backend all
./crank test tests/pass/dyn-local.crk --backend all
```

## Networking

The [TCP launcher](../../tools/connected_stream/README.md) must enforce
endpoint grants and clean up idle connections on Windows and POSIX.
Inherited connections and listeners use POSIX descriptors or Windows
socket sharing. Both paths must restore the original blocking mode.
Frame forwarding must agree across all four backends on short chunks,
missing rights and partial frames.

```sh
python3 -m pytest -rs tests/test_net_connection.py tests/test_net_exact.py tests/test_connected_stream.py tests/test_network_policy.py tests/test_stream_framing.py tests/test_stream_read_exact.py
```

## SIMD

Compare integer and floating-point masks against scalar results on x86-64 and AArch64. Check
that v128 modules retain call targets, typed errors and debug locations.
[Vector lowering](../reference/simd-int.md) remains opt-in. The structural
decoder does not authorize instruction weights for the performance gate.

```sh
python3 -m pytest -rs tests/test_simd_*.py
# On Linux with QEMU, Zig, Clang and LLVM objdump
python3 tools/checks/simd_native_probe/arm64.py
```

## Platform parity

Run the native cases on their target hosts. Check macOS explicit ThinLTO
and full LTO, Windows child-handle cleanup, and borrowed WASI cancellation
during input, output and flush. Test `run-wasi-filter` on both Wasm backends with explicit stream
grants. Track host-specific exclusions in the [CI guide](../guides/ci.md).

```sh
python3 -m pytest -rs tests/test_native_lto.py tests/test_process_windows_*.py tests/test_wasi_held_streams.py
```

## Tooling

Verify numeric Wasm parameter types and lexical scopes with LLVM. Trace
mutations of outer locals from inside nested blocks with Node. Check that lock diagnostics
identify stale compiler, root and file digests without rewriting the lock.

```sh
python3 -m pytest -rs tests/test_direct_wasm_dwarf.py tests/test_crank_lock.py
```
