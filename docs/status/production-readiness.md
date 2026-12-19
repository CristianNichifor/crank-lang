# Production readiness checks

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
python3 -m pytest -rs tests/test_task_file_*.py tests/test_parallel_file_reads_cli.py tests/test_native_parallel.py tests/test_wasm_workers_cli.py
python3 tools/checks/wasm_thread_probe/run.py
./crank test tests/pass/sync-channel.crk --backend all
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
python3 -m pytest -rs tests/test_connected_stream.py tests/test_network_policy.py tests/test_stream_framing.py tests/test_stream_read_exact.py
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
