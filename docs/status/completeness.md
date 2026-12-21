# Completeness: what Crank needs before self-hosting

Status: decided gate, 2026-12-11, approved by the owner. Statuses checked
2026-12-14 against batch 8 (#182, merged into `dev` as c2b6b394; its tests passed
in CI run 49266294049). Selected status rows were checked against `dev` at
4719c9f6 (#239) on 2026-12-18. Memory safety and library entries
were reviewed through 1366ae64 (#245). F22 to F25 were checked against
`dev` at a25ef89f (#256) on 2026-12-19. The [feature matrix](production-readiness.md)
compares [#258](https://github.com/CristianNichifor/crank-lang/pull/258),
merged as `038f953a`, with [#259](https://github.com/CristianNichifor/crank-lang/pull/259), merged as `af514bef` on 2026-12-20.

The [current coverage report](production-readiness.md#nightly) tracks changes
through #264 and the next nightly batch. Multi-sender scalar rings and the
Direct Wasm compute scheduler expand F23 coverage. General blocking I/O,
cross-host validation and the remaining F22–F25 gates are still open.
Nightly entries describe changes tested separately from #259.
F22–F25 remain partial. Private experiments do not close these gates.
This page turns the gap inventory
([docs/status/language-gaps.md](language-gaps.md)) and the [roadmap](../../ROADMAP.md)
into one checkable list. The original numbered phases 2–5 are now organized
under the roadmap phases, in the owner-approved order revised 2026-12-18:
A2 (SIMD), B, C, D, E, A (performance), then F (self-hosting).

**Rule: self-hosting (ROADMAP phase F) starts only after phase A and every
item in the checklist below is met.** Until then the compiler stays in Python and
selfhost work stays parked.

Evidence labels: a status cites SPEC.md, a file, a PR or a branch. A branch
means the work exists but is **not merged**. Effort marks are **estimates**:
S is one PR or less, M is two to four PRs, L is five or more PRs or a design
round. Statements about other languages are **(general knowledge)**: they are
from memory and were not checked against their sources.

## 1. Checklist

Every item must hold on `dev`, with differential tests on the four
backends (interpreter, native, Clang Wasm, Direct Wasm) and a count-gate
run, as the ROADMAP standing rule requires.

Status: **met**, **partial** (part landed), **branch** (work exists, not
merged), **designed** (a design, no code), **open** (no design or no work).

| # | Criterion | Reason | Status |
| --- | --- | --- | --- |
| F1 | Typed errors (slice T1) merged; `core:fs` and `core:io` return error enums | Fixes the error table before more library signatures (DESIGN-ORDER row 11) | **met**: #145, #158, #163, #170, #174, and #182 for the rest: `!T` and `fail "text"` are gone (E316, `tests/reject/error-without-enum.crk`), and every builtin that can fail names its enum (`tests/pass/builtin-errors.crk`; SPEC.md, "Typed errors") |
| F2 | `core:option` `Option(T)`, used by map lookups | One optional shape instead of one per library (STDLIB-DESIGN X-2) | **met**: #162, `core/option.crk`, `map.find`. `Option(ref T)` is still E130 |
| F3 | Enum variants with named fields, and destructuring in match arms | AST and diagnostic payloads for a compiler | **met**: #165, `tests/pass/variant-fields.crk` |
| F4 | Labelled `break`/`continue`; call-site inference of comptime arguments | Parser and checker loops; generic calls without repeated type arguments | **met**: labels #146, inference #148 |
| F5 | `Cleanup` and `MustConsume`; a token whose close can fail can be closed | Phase 2 exit rule (LANGUAGE-GAPS section 8) | **met**: `Cleanup` and `MustConsume` #150; an unclosed `File` is E331 #167 |
| F6 | Explicit allocator arguments for every allocating intrinsic; `bounded` profile | MEMORY-DESIGN D3 and D5, phase 2 exit | **met**: every builtin and every function of `base:` and `core:` that makes storage takes the caller's allocator or uses that of the caller's container (`allocator_of`); none calls `system_allocator()` (`tests/test_no_hidden_heap.py`, SPEC.md, "Borrowed allocator authority"). `bounded` profile and E740 #152. Two limits: `arena(mut heap, bytes)` takes its block only from a system allocator, and the host adapters of native and WASI builds use heap memory of their own inside one file, directory or argument call, and free it before the call returns |
| F7 | `IO` and `Stream` read real handles at run time | ROADMAP phase 2 exit | **met**: `FileAccess` and `Stream` carry real handles #149; `IO` holds two streams, and `context_of` binds others (SPEC.md, "Host capability tokens"; `tests/test_io_context.py`). Not offered: a `Stream` over memory or a file, which capturing output in a test needs |
| F8 | Distinct types; `core:path` and `DirectoryAccess`/`FileAccess` with directory listing; `Files` removed | Phase 3 file I/O; logic-flaw rows of LANGUAGE-GAPS 3.15 | **met**: distinct types #144; `core:path`, `DirectoryAccess` and directory listing #156; `FileAccess`, create, replace, rename, delete and sync beneath a `DirectoryAccess`, `Files` removed, and `host.anywhere` as the separate right to open any path of the host (SPEC.md, "Directories"; `tests/test_dir_changes.py`). `dir.append` and `fs.read_at` serve `applications/kv`. `fs.size` and `fs.resize` (truncate or grow) on a `FileAccess` (`tests/test_fs_metadata.py`). Not offered: file locks, file kind and times |
| F9 | Capability effects enforced, not only reported | LANGUAGE-GAPS 3.15 (E3) | **met**: `[permissions]` in `crank.toml`, E410 and E414, #178 (SPEC.md, "Permissions per library") |
| F10 | `core:fmt` format writer | Every tool prints diagnostics | **met**: `core:format` #151 |
| F11 | Narrow integers (`i8`, `i16`, `u16`); SPEC text for the numeric intrinsics | C layouts; phase 5 entry | **met**: `i8`, `i16`, `u16` and `int.*` for every width, #178 (SPEC.md, "Integer types" and "Integer functions"). Passing them to C is F15 |
| F12 | Stack-overflow trap R011, trap source locations, debug line mapping to `.crk` | A compiler written in Crank must be debuggable | **met** (scope decided 2026-12-14). Native and Wasm debug builds report R011 and trap lines (#157 and #164). Release builds, C imports, pool workers and native libraries with C exports also support R011 (#181, `tests/test_trap_reports.py`). Ordinary release builds omit trap reports except for R011 without a source line. Native libraries with C exports retain reports in release builds. Debug builds map native and Clang Wasm code to `.crk` lines with `#line` (`tests/test_debug_lines.py`). A check in a runtime helper can stop in the C header above the source line. Debuggers show generated C names. Direct Wasm uses `name` and `crank.places` for function names, with optional `--line-table` for statement locations in engine traps. [`--dwarf`](../../HOST-ABI.md#debug-data) emits DWARF 4 lines, functions, scalars, eligible records and stable aliases. Incomplete layouts, resizable buffer aliases and bindings without surviving control-flow boundaries can lack typed locations. Emission sessions omit trap reports and lines. |
| F13 | Test filter, named `traps` tests, leak-checked test allocator | Library quality before self-host scale | **met**: `--filter` and `traps` #166; leak check per test #175. Trap tests use named traps in current syntax (SPEC.md, "Tests") |
| F14 | Structured tasks with cancellation, native parallelism, Wasm semantics and a thread-safe allocator | ROADMAP phase 4 | **met**. All four backends support tasks, cancellation and deadlines. The compiler checks sharing. Native `task.parallel(host)` with `--threads N` runs eligible tasks on threads. Other ordinary builds run tasks sequentially. The system heap is thread-safe (SPEC.md, "Structured tasks"). F22 and F23 cover guarded reads and experimental Wasm workers. |
| F15 | Phase 5 exit: WASI with files (path_open, preopens) under Wasmtime in CI on both Wasm backends; C records in `extern`; one component world, after F21 | ROADMAP phase 5 | **met**: WASI preview 1 standard streams, arguments, environment and files (`core:fs` and `core:dir` beneath the directory given as `.` or `/`, SPEC.md "Files under --wasi"), under Wasmtime in CI on both Wasm backends. One component world: `--target wasm --component` writes `module.wit` and `module.component.wasm` from the description of the exports that also gives `module.h` and `module.hpp` (SPEC.md, "Component exports"); `python scripts/check_wasmtime.py --group component` asks the interpreter, a native build through `module.h` and the components of both Wasm backends under Wasmtime 51 the same six calls and gets the same answers. C imports take every C number type, `bool`, `char` and records behind pointers, and link system libraries, #180 (SPEC.md, "base:c types"; tests/test_c_types.py) |
| F16 | Per-target file variants for `core` modules | A WASI and a native `core:fs` | **met**: `name.native.crk` and `name.wasm.crk` with one compared interface (SPEC.md, "Files for one target"); `crank api` prints it for each target. No `core` module uses it yet: `core:fs` is one text, whose host calls each target serves |
| F17 | Diagnostic registry on `dev`, with a test that fails on a missing code | Stable codes before a second compiler emits them | **met**: registry in docs/design/design-order.md section 3, `tests/test_diagnostic_registry.py` #155 |
| F18 | The five showcase programs (section 4) build and agree on four backends | End-to-end proof that the pieces fit | **met**: b `applications/log_summary` #171 and c `applications/config_check` #177, a `applications/search`, d `applications/link_check` and e `applications/kv` run on four backends (`tests/test_search.py`, `tests/test_link_check.py`, `tests/test_kv.py`); a, d and e also run under Wasmtime in CI with one folder. e reads keys into arenas and file-backed values directly into the output buffer, rolling back incomplete lines. The C port uses a scratch buffer. The growing index and waiting records stay on the heap. The application has a C port, `benchmarks/programs/kv/main.c`, that agrees with it on every case of the workload (`tests/test_kv_benchmark.py`). `Cleanup` fits nowhere in e: the handles are `MustConsume`, and a guard for the lock would hold `ref DirectoryAccess`, which E172 refuses (`tests/reject/capability-drop-guard.crk`), so `defer` is the right form. First count, one run each on the medium batch (100,000 lines, 10,000 keys) on a laptop without Valgrind, user-space instructions of the processor through `tools/icount.c`: 76,779,381 for e and 67,438,009 for C, 1.14x, with the same output and the same store left behind. The Cachegrind job fails when e executes more than 1.25 times the instructions (`Ir`) of its C port (`MAX_C_RATIO` in `scripts/bench_cachegrind.py`; a local dry run of that gate with the processor counter gave 1.1386x). The first CI count, cachegrind job of run 49897287853 (PR #191, x64), was kv 79,442,050 `Ir` against C 68,386,536, 1.1617x, under the 1.25x limit. |
| F19 | Performance bar met (section 5) | The starter gate applies throughout. Dedicated optimization follows phase E | **met** for the historical starter gate: the December 14 competitor runs on two processors (49303788959 and 49342811500, section 5) had no workload above 1.11x C in native wall time. Phase A still requires fresh measurements of the complete language and a review of every workload against the 1.0x C target in instructions and wall time |
| F20 | Specialisation limits (256 functions, 256 data instances) measured on a compiler-sized program | LANGUAGE-GAPS 3.2, X6 | **met** in batch 10: measured (section 6), and the limits are gone: a compiler needs about 1,000 function and 250 data instances, at most about 4,300 and 650 (estimates). Only a chain of copies without end is refused, E183 (SPEC.md, "Copies without end"; tests/test_endless_copies.py, `tests/pass/many-copies.crk`, `tests/reject/endless-copies-*.crk`) |
| F21 | Another language can call a Crank library with slices, records and errors: `export extern "C" fn`, then error enums across the border | Replacing a program step by step starts at a C symbol; decided ahead of components (docs/design/language-direction.md section 8, Q1) | **met**: C exports with slices, records and typed errors, on native and both Wasm backends, #180 (SPEC.md, "C exports"; tests/test_c_exports.py, tests/test_c_exports_wasm.py, tests/test_c_export_errors.py); emitted C, static library and recipes, #180 (docs/guides/calling-crank.md, tests/test_recipes.py); trap reports with the hook `LIBRARY_on_trap`, #181 (tests/test_library_trap_reports.py). Not part of this item: owned handles for C, and a trap still ends the process |
| F22 | File and network I/O inside tasks on all four backends | Owner gate before any self-hosting step (2026-12-17). A compiler reads many files | **partial**. Hosted Linux and macOS builds can opt into [guarded groups](../reference/function-effects.md) of two to eight distinct stable regular-file reads. An eligible single read can use an opt-in deadline. [Nightly](production-readiness.md#nightly) adds a shared deadline for a checked group. The interpreter and native code can claim a preconnected TCP stream. On POSIX, [guest requests](../reference/net.md) can dial or accept on exact grants, including [ordered batches](../reference/net.md#ordered-batches) in one guest. Both cursor and positioned reads support deadlines. The [guarded write option](../design/threads-and-task-io.md#guarded-writes) can run independent literal writes together. File tasks run on the caller by default. The [TCP host](../../tools/connected_stream/README.md) supplies granted streams and [WASI filters](../guides/wasi-held-streams.md) borrow host streams. The [Linux scratch example](../../tools/connected_stream/README.md#file-tasks-on-a-tcp-stream) runs file and TCP tasks on all four backends. POSIX hosts can run independent granted sessions concurrently. General task I/O still needs ordering, fallback and cancellation guarantees across the four backends. |
| F23 | Multi-threading beyond `task.parallel`, and a decision and plan for Wasm threads | Owner gate before any self-hosting step (2026-12-17) | **partial**. The native pool uses pthreads and Windows threads. [Wasm workers](../reference/wasm-workers.md) run compute-only groups with up to eight Node workers plus the caller, integer atomic cells and plain records. The [worker probe](../../tools/checks/wasm_thread_probe/README.md) tests reuse, isolation and cancellation. Nightly adds `--wasm-backend direct` to `crank run-wasm-workers` and supports floating-point scalars and fields on both runners. Clang remains the default. [Bounded channels](../reference/sync.md) support scalar and four-field messages outside these worker runners. Nightly adds fixed-width scalar blocks, [runtime-sized work batches](../reference/work.md) and a [scoped POSIX team](../../tools/checks/native_team/README.md) for C exports. A general Wasm scheduler and portable language-level threads remain open. See the [thread and I/O plan](../design/threads-and-task-io.md). |
| F24 | Explicit SIMD vector types, tested on all four backends | Owner gate before any self-hosting step (2026-12-17). Phase A2 supplies vector types before dedicated optimization | **partial**. The four backends exercise scalar vector operations. [Integer SIMD](../reference/simd-int.md) and [floating-point SIMD](../reference/simd-float.md) include opt-in native arithmetic, comparisons and mask selection. Experimental Direct Wasm lowering covers integer and floating-point v128 operations. The [price audit](../../tools/profiling/simd_pricing_probe/pricing.md) leaves 51 weights pending review. The [SIMD design](../design/simd-first-slice.md) requires target coverage and reviewed opcode prices before public activation. The production profiler rejects unpriced SIMD. |
| F25 | Linux, macOS and Windows built and tested in CI on `macos-latest` and `windows-latest` | Owner gate before any self-hosting step (2026-12-17), ROADMAP phase E | **partial**. The [Linux x64 and arm64](https://github.com/CristianNichifor/crank-lang/actions/runs/50596091459) and [Windows](https://github.com/CristianNichifor/crank-lang/actions/runs/50596091432) workflows passed at the #259 PR head `bbb8c6fe`. The [macOS run](https://github.com/CristianNichifor/crank-lang/actions/runs/50538661455) cited here covers the earlier `a25ef89f`. Explicit LTO uses ld64.lld on macOS and lld-link on Windows. Remaining exclusions need equivalent checks on their target hosts. Some process and filesystem operations still differ. The [CI guide](../guides/ci.md#macos-and-windows), `tests/conftest.py` and `scripts/ci_platform_corpus.py` track exclusions. |

## 2. Lanes

Four lanes, each working mostly on its own files. `crank_lang/frontend/frontend.py` and
SPEC.md are shared by lanes A to C, so only one lane's frontend PR is in
review at a time. Showcase tags: **a** to **e**, see section 4.

Done: A1-A5, A7, A8, B1, B2, B3, B6, C2-C6, D1 (dense map, #181), D5, D7.
The original exits for B4, C1, C8 and D6 are met (F7, F12, F14, F15).
Further debugging, stream support, interop and concurrent I/O remain in the phase map.
Started: C7 (clock and deterministic random), D2 (range proof), D4.
A6, B5 and D3 remain open. Section 1 has the evidence.
Remaining performance optimization in lane D (D1–D4) is deferred to phase A,
after portability. The test runner, task and diagnostic work in D5–D7 remains
feature work. Existing benchmarks and count gates apply to every slice.

### Lane A: language core (`crank_lang/frontend/frontend.py`, SPEC.md grammar, `tests/reject`)

| Step | Work | Depends on | Reuse | Showcases |
| --- | --- | --- | --- | --- |
| A1 | Typed errors T1 | none | `feat/typed-errors` | a b c e |
| A2 | `core:option` `Option(T)`; map lookups return it | none | none | b c |
| A3 | Comptime argument inference | none | `feat/generics-g1`, then `feat/generics-g2` | b c |
| A4 | Labelled `break`/`continue` | none | none | a c |
| A5 | Named-field variants and destructuring (G3) | A1 | none | c |
| A6 | Typed errors T2: context and location on propagation. [Configuration parsing](../../examples/config-location.crk) supports caller-owned locations. General propagation remains open. | A1, A5 | none | c |
| A7 | Distinct types | none | none | a |
| A8 | Narrow integers; numerics SPEC text | none | none | |

### Lane B: memory and runtime safety (`crank_lang/backends/shared/backend_cleanup.py`, `crank_lang/semantics/ownership.py`, `base/cleanup.crk`, `crank_lang/backends/shared/resource_profile.py`, `runtime/c/c_runtime.h`)

| Step | Work | Depends on | Reuse | Showcases |
| --- | --- | --- | --- | --- |
| B1 | `Cleanup`, `MustConsume`, one destruction order | none | `feat/cleanup-s1` | e |
| B2 | `bounded` profile, E740 | none | `feat/profiles` | |
| B3 | Explicit allocator arguments for `buffer`, `buffer.fill`, `clone`: done | B1 | none | e |
| B4 | Debug line mapping; then R011 and trap locations (G5) | none | `feat/debug-lines` | d |
| B5 | Returnable and containable arenas; `Box` | B1, B3 | `feat/slab-niche` (layout evidence) | e |
| B6 | Thread-safe allocator variant | B3 | none | |

### Lane C: host, standard library, WASI (`core/*.crk`, `crank_lang/backends/c/os_host.py`, `crank_lang/backends/shared/wasi_target.py`, `crank_lang/backends/direct_wasm/wasi_os.py`, `crank_lang/backends/direct_wasm/direct_wasm_io.py`, `runtime/c/c_files_runtime.h`)

| Step | Work | Depends on | Reuse | Showcases |
| --- | --- | --- | --- | --- |
| C1 | `IO` and `Stream` read real handles | none | none | a b d |
| C2 | `core:path`, `DirectoryAccess`, `FileAccess`, `open_dir`, `entries`, `open_read` | A7 for `SafePath` (a record stand-in can come first) | `docs/design-stdlib` section 4.1 | a e |
| C3 | Append, atomic `rename`, `fsync` | C2, A1 | none | e |
| C4 | WASI `path_open` and preopens mapped to `DirectoryAccess`; Direct Wasm float printing under `--wasi`; Wasmtime CI with file fixtures | C2 | `feat/direct-wasi-floats` | d (a on Wasm) |
| C5 | `core:fmt` | none | `feat/format-f2` | b c |
| C6 | Enforced capability effects in `crank_lang/semantics/function_effects.py` | C2 | none | a d |
| C7 | Clock, random and environment tokens (G9); file variants (G7) | C1 | none | |
| C8 | C records in `extern`; one component world | A8 | none | |

### Lane D: performance, build and tests (`core/map.crk`, backend performance passes, `crank_lang/backends/c/native_build.py`, benchmark scripts, `crank test`)

| Step | Work | Depends on | Reuse | Showcases |
| --- | --- | --- | --- | --- |
| D1 | Map key buffer (#131, closed unmerged); choose a Swiss-table map or seeded hashing on the count gate | none | #131, `perf/swiss-map-3`, `perf/seeded-hash-2` | b |
| D2 | json: range proof for the digit loop, then a wall-time profile | none | none | c |
| D3 | sort and group-by: profile and fix | none | none | b |
| D4 | Build time: smaller emitted C, artifact reuse, a compiler-throughput count gate | none | `perf/compile-speed-2`, `docs/fast-compiler` | |
| D5 | Test runner (G6): filter, trap tests, leak check | B1 | none | |
| D6 | Parallel tasks on native, defined on Wasm (CONCURRENCY-DESIGN C3 onward) | B6 | none | |
| D7 | Diagnostic registry (G0) | none | `docs/design-order` | |

## 3. Competitor matrix

Crank status: **have**, **partial**, **designed**, **missing**. Every cell
in the C, Rust, Go, Zig, Odin and Swift columns is **(general knowledge)**.

| Axis | Crank | Evidence | C | Rust | Go | Zig | Odin | Swift |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Memory safety | have in safe code; partial for `unsafe` | ownership and origins, also for views inside values (SPEC.md; docs/reference/stored-views.md); #245 checks active raw pointer loans and parameter lifetimes in the interpreter. General aliasing and provenance rules for `unsafe` remain open | none | borrow checker | GC | checks in safe build modes | bounds checks | ARC, exclusivity |
| Error handling | have | error enums only, no text errors (#182); `include`, `catch \|e\|` (SPEC.md, "Typed errors"); no source location on propagation | errno | `Result` | values | error sets | multiple returns | typed `throws` |
| Generics and traits | partial | static traits, bounds, associated types, defaults (SPEC.md, "Static traits"), inference #148 and `impl Equal for T from fields` (#219). [Field-derived ordering](../../tests/pass/traits-derived-order.crk) and [borrowed trait dispatch](../reference/borrowed-dispatch.md) are available. Nightly adds [generic record ordering](../../tests/pass/traits-derived-generic-order.crk), [field-derived hashing](../reference/derived-hash.md), [descriptions](../reference/derived-describe.md), [concrete associated types](../reference/iteration.md), [record and enum bounds](../reference/generic-data-contract.md), and [nested record arguments](../../tests/pass/dyn-nested-record.crk) on borrowed methods. Generic `Equal` derivation, generic enum ordering and hashing, and escaping trait views remain open | macros | full | type parameters | `comptime` | parametric polymorphism | protocols |
| Pattern matching | partial, by decision | wildcard, literal, range, several payload-free variants or literals per arm, named fields, one nesting level; no guards or match expressions (SPEC.md, "Enums and exhaustive matching") | `switch` | full | `switch` | `switch` with ranges | `switch` | full |
| Concurrency | partial | `task_scope`, cancellation, deadlines (SPEC.md), `base:atomic`, native `--threads` and `task.Givable` / `task.Shareable`. Guarded file groups and experimental Wasm compute workers cover part of F22 and F23 | threads | threads, async | goroutines | threads | threads | structured async, actors |
| I/O and filesystem | partial | streaming files, `core:path`, `DirectoryAccess`, directory listing (missing Wasm listing support reports `fs.Error.Unavailable` since #239), `fs.size` and `fs.resize` (`core/fs.crk`, `core/dir.crk`); open-file kind (#242). Locks and timestamps are experimental | libc | `std::fs` | `os`, `io` | `std.fs.Dir` | `core:os` | Foundation |
| Networking | partial | Numeric IPv4 and IPv6 endpoints (#242 and #243). The [standalone stream host](../../tools/connected_stream/README.md) can connect to a granted numeric endpoint or use an inherited connection or listener. [Guest requests](../reference/net.md) on POSIX and Windows support single connections and ordered batches on the interpreter, native and hosted Wasm backends. An inherited or shared listener can serve each granted peer in a fresh guest. WASI Preview 1 supports one granted preconnected stream via `--wasi-socket` or one guest request via `--wasi-requests`. Guest-owned listeners and DNS remain open | sockets | `std::net` | `net` | `std.net` | `core:net` | Network |
| FFI and C interop | partial | imports of every C number type and `[]u8`, `base:c` pointers, records behind them, callbacks, `.o`/`.a`/bitcode and system library linking. C exports with slices, records, typed errors and a trap hook (F21). Native library builds generate `module_ctypes.py` for Python on supported targets ([Calling Crank](../guides/calling-crank.md)). [Header import](../reference/c-interop.md) supports a subset of C via `crank bindgen`. Variadic functions and owned handles remain open | native | `extern`, bindgen | cgo | C import | `foreign` | Clang importer |
| WASI and components | partial | WASI preview 1 streams, arguments, environment, exit and files; one given directory. One component world of the C exports (`--component`); [WASI 0.2 filters](../guides/wasi-held-streams.md) on granted standard streams and, on nightly, preopened files. General component imports and resources remain open | wasi-libc | WASI targets | `wasip1` | WASI target | WASI target | partial |
| Packaging and build | partial | `crank.toml` collections and `crank.lock` pin named-root source bytes. `crank lock --check` checks the inventory and builds verify imported files (E802). Per-package `allow-unsafe` (E805) and `crank sbom` (SPDX or CycloneDX) exist. [Collections](../reference/collections.md), [compiler guide](../guides/compiler-guide.md), `tests/test_crank_lock.py` and `tests/test_sbom.py`. #236 rejects malformed version, root and metadata field types and duplicate file paths, including in SBOM generation. Nightly adds `--reproduce-check` and opt-in reuse of matching Direct Wasm release outputs. Automatic dependency resolution remains missing. The `vendor:` layer is defined and bindings are deferred until needed | none | cargo | modules | build.zig | collections | SwiftPM |
| Language server | have | `crank lsp` (#136): diagnostics, hover, rename, completion, formatting | clangd | rust-analyzer | gopls | zls | ols | sourcekit-lsp |
| Formatter | have | `crank fmt`, `crank_lang/tooling/source_formatter.py`, format workflow | clang-format | rustfmt | gofmt | `zig fmt` | odinfmt | swift-format |
| Test runner | have | `test` blocks on four backends, `--filter`, `traps`, leak check, `--coverage` line coverage on the interpreter (SPEC.md, "Tests"). Nightly adds [native statement coverage](../../tests/test_native_coverage.py) with `--native-coverage`. #242 adds `crank fuzz` for generated compiler tests. Application replay and bounded minimization are available. General input generation for user programs remains open | none | `cargo test` | `go test`, fuzzing | `zig test`, leak check | `core:testing` | XCTest |
| Debugger | partial | debug builds, and C libraries in every build, name the `.crk` line of a trap. Native and Clang Wasm debug builds map lines to source (`tests/test_debug_lines.py`). Debuggers display generated C names. Direct Wasm has opt-in DWARF 4 with source locations, scalars, eligible records and stable aliases. Nightly adds tagged enums, fixed arrays and selected mutable element aliases | gdb | gdb, lldb | delve | lldb | debuggers via PDB/DWARF | lldb |
| Profiler | have | `crank profile --alloc / --functions / --compiler`; #238 uses the native target executable name and wide CRT paths for Windows allocation reports | perf | perf | pprof | perf | external | Instruments |
| Standard library breadth | partial | map, set, list, pool, option, sort, text, parse, format, path, dir, fs, io, host, [process](../reference/process.md) (POSIX and Windows native and interpreter, E209 on Wasm), deterministic [random](../reference/random.md), and capability-based wall-clock time and sleep ([time](../reference/time.md), #221). `bytes.split_once` returns `Option(bytes.SplitPair)` with two borrowed byte views around the first matching separator and no allocation (#237, SPEC.md, `tests/pass/bytes-split-once.crk`, rejection cases and `benchmarks/programs/split-once` count workload). #242 adds OS entropy, open-file kind, JSON validation and string output, byte regex matching and numeric IPv4 endpoints. #243 and #244 add numeric IPv6 endpoints, JSON traversal, decoding and serialization, regex alternatives and match offsets, and process argument rollback. #259 adds streaming JSON Lines, process wait budgets and one-shot TCP requests on POSIX. Nightly adds [UTF-8 stream validation](../reference/utf8.md#validate-a-stream-and-count-scalar-values), [ordered map removal](../reference/map.md#removal), [bounded regex replacements](../reference/regex.md), [configuration error locations](../../examples/config-location.crk) and Linux process group timeouts. Public timestamps, locks and reusable guest sockets remain open | libc | large | very large | large | large | large |
| Compile speed | missing | 0.96-1.15 s per native build against 0.08-0.34 s for C (run 49266380539, 2026-12-14) | fast | slow | very fast | slow | fast | slow |
| Portability and targets | partial | x86_64 and arm64 Linux in CI (`correctness.yml`), wasm32; macOS and Windows workflows exist, with platform gaps (F25) | everywhere | tiered | many | cross by default | several | Apple, Linux |

### Phase map

The remaining work in the matrix above, along with explicit SIMD, belongs to a phase of the [roadmap](../../ROADMAP.md#phases-ahead)
(A2 SIMD, B language core, C library, D interop and tooling, E portability,
A performance, F self-hosting; revised 2026-12-18).

| Row | Phase |
| --- | --- |
| SIMD lowering, target coverage and instruction prices | A2 |
| Memory safety (`unsafe` aliasing and provenance) | B |
| Generics and traits (generic equality, generic enum ordering and hashing, escaping trait views) | B |
| Pattern matching | B, only if the owner reopens the decision |
| Concurrency (parallel I/O, cancellation during host calls, Wasm threads) | B |
| I/O and filesystem (locks, file kind and timestamps) | C |
| Standard library breadth; networking (partial) | C |
| FFI and C interop (ctypes generator shipped, other interop gaps remain) | D |
| WASI and components (WASI 0.2) | D |
| Packaging and build (remaining named-root lockfile portability, dependency resolution) | D |
| Debugger (variables, Direct Wasm DWARF) | D |
| Test runner (user-program fuzzing), PGO measurement | D |
| Portability and targets | E |
| Compile speed (missing) | A, after E |

## 4. Showcase programs

Each must build native and on both Wasm backends and agree on all four
backends (F18).

| Program | What it proves | Critical path |
| --- | --- | --- |
| a. `applications/search`: a sandboxed file search | `DirectoryAccess` and `Path`, directory walking, enforced effects | A1, A4, A7, C1, C2, C6 |
| b. Log summariser | maps, formatting, typed errors | A1, A2, C5, D1 |
| c. Config/JSON validator with line and column diagnostics | `match`, `Option`, typed errors with payloads | A1, A2, A5, A6, C5 |
| d. One program native and as a capability-gated Direct Wasm module under Wasmtime | WASI files through preopens, effects | B4, C1, C2, C4, C6 |
| e. `applications/kv`: a small persistent key-value store | arenas, handles, `Cleanup`, file I/O | A1, B1, B3, B5, C2, C3 |

## 5. Performance bar

- **Starter gate for "complete":** every workload in the competitor job is
  at most **1.25x C** natively (wall time in CI, confirmed by instructions
  under the count gate).
- **Target:** **1.0x C or better on every workload in both instructions and elapsed time.** Pursue this target in phase A after the language features and portability
  are complete, before self-hosting. The starter gate remains the threshold
  for F19, and per-change count gates retain their thresholds. Review any
  remaining performance gaps before starting F. The data below is historical
  and predates the full feature set.

**Wall time.** Two competitor runs of 2026-12-14: 49303788959 (4cb6ae52, batch 11,
AMD EPYC 7763) and 49342811500 (c4e259a8, batch 12, Xeon 6975P-C). Each number is
the median of the per-round ratios, with 41 rounds on medium and 21 on large input
(config-arena: ratio of the medians of 3 rounds). The runners are shared, so a
difference of a few percent means little. Native is process time, Wasm is guest
time. A new run starts with `gh workflow run "benchmark competitors" --ref dev`.

| Workload | Native vs C, medium: EPYC, Xeon | Native vs C, large: EPYC, Xeon | Direct vs Clang Wasm, medium (Xeon) | Direct vs Clang Wasm, large (Xeon) | Next lever |
| --- | ---: | ---: | ---: | ---: | --- |
| packets | 1.02x, 1.02x | 0.99x, 1.01x | 0.89x | 0.86x | none |
| nbody | 1.02x, 1.00x | 1.04x, 0.99x | 0.69x | 0.72x | none |
| config-arena | 1.09x, 1.04x | 0.97x, 0.96x | 1.15x | 1.44x | none |
| group-by | 1.01x, 1.03x | 1.00x, 1.02x | 1.34x | 1.48x | D3 |
| expressions | 1.02x, 1.00x | 0.99x, 1.04x | 1.16x | 0.96x | none |
| binary-trees | 0.84x, 0.83x | 0.84x, 0.83x | 0.98x | 0.93x | none |
| word-count | 1.00x, 1.06x | 0.97x, 1.08x | 1.22x | 1.39x | wall-time profile |
| sort | 1.03x, 0.99x | 1.05x, 0.97x | 1.13x | 1.33x | D3 |
| json | 1.04x, 1.05x | 1.09x, 1.06x | 1.43x | 0.86x | wall-time profile (D2) |

On small input the highest ratio is config-arena with 1.11x, then 1.05x; these runs
take about 0.5 ms, so process start weighs most.

Do not compare these numbers with runs before 9a494316. Until then all programs
shared one fixed order of runs. That order gave json 1.17x to 1.28x C on the Xeon
6975P-C, where 41 rounds of large runs alone gave 1.08x.

Fewer instructions do not always mean less time: group-by needs 11.6% fewer native
instructions after batch 12 (medium input), but its large input took no less time
on the Xeon: 61.2 ms before batch 10 (run 49284309185), 62.2 ms now.

The config-arena Wasm columns are the first call; the fourth call is 1.21x on
medium and 0.92x on large.

**Instructions.** They do not show page faults and cache misses, so they do not
settle the starter gate: before the dense map, word-count on large input needed
0.78x the instructions of C (201.9 against 259.0 million, local count at
4fcb7c77) but 1.33x its time. Cachegrind run 49263095802 (#182 at 90d1d855, same
tree as c2b6b394, medium input) has packets at 0.891x, nbody at 0.924x,
word-count at 0.927x (1.081x at #179), expressions at 0.979x and binary-trees at
1.127x. The other workloads are not in that job.

**Build time**, full command with warm caches, same competitor run. It is not
part of the starter gate (D4); the compiler has its own instruction gate,
`compiler throughput` (#175, docs/guides/ci.md).

| Build | Eight programs | config-arena |
| --- | ---: | ---: |
| Crank native, release | 0.96-1.13 s | 1.15 s |
| Crank Direct Wasm | 0.80-1.02 s | 1.10 s |
| Crank Clang Wasm | 0.94-1.12 s | 1.14 s |
| C | 0.08-0.13 s | 0.34 s |
| Rust | 0.15-0.25 s | 0.47 s |
| Go | 0.03-0.04 s | 0.04 s |
| Zig | 12.1-14.3 s | 14.0 s |

Every compiler took longer than in run 49104860090 except Go: the processor is
another one.

## 6. Specialisation limits (F20)

Measured 2026-12-14 at c2b6b394, with the limits of 256 functions and 256 data
instances raised in a scratch copy. They are gone since.

**How many instances a compiler needs.** A self-hosted compiler was begun and
parked (`refs/archive/feat/selfhost-s2`, b5b66e4c). Counted with the compiler of
that commit:

| Program | Lines | Function instances | Data instances |
| --- | ---: | ---: | ---: |
| `selfhost/parser-driver.crk` with parser and lexer, today | 656 | 11 | 3 |
| archived lexer, parser, checker and Wasm emitter | 5,149 | 90 | 23 |
| `applications/log_summary`, today | 552 | 50 | 7 |
| `tests/pass/bytes-words.crk`, the most of 402 programs in the tests and examples | 47 | 75 | 3 |

Lines are without `core:`.

- **Estimate, lists only:** about 1,000 function and 250 data instances. The
  Python compiler has 45,837 lines, three ported passes grew by 1.24x, and the
  archived compiler has 17.5 function and 4.5 data instances per 1,000 lines.
- **Estimate, upper end:** about 4,300 and 650, if each of the 217 classes of the
  Python compiler becomes an element of one list (5 functions, 1 data type) and
  one map (15 functions, 2 data types).

**What an instance costs.** A generated program of 50,372 lines, with 256 uses of
`core:owned_list`, over 256 element types or over 45. The difference is 1,055
function and 211 data instances. CPU seconds of the whole command, laptop with
16 threads under load, least of 3 runs, one run for the two marked *:

| Command | 1,280 instances | 225 instances | Per function instance |
| --- | ---: | ---: | ---: |
| `crank check` | 27.4 | 23.2 | 4 ms |
| `build --emit c` * | 42.4 | 36.6 | 5 ms |
| `build`, Direct Wasm * | 73.1 | 64.9 | 8 ms |
| `build --target native` | 179 | 85 | 89 ms |
| `build --target native --release` | 237 | 122 | 109 ms |

In a program without the other 47,000 lines a native instance costs 29 ms in debug
and 42 ms in release. An instance of a `core:map` function costs more, 12 ms in
`--emit c` and 58 ms in release, because it has more code. So Clang pays for the
code, and a limit on the count saves nothing for a program that needs it.

**Closures.** Each literal passed to a `ref fn` parameter copies the function that
takes it; that limit was 256 copies per function. A program with 1,024 such calls
against the same program with the loops written out, CPU seconds, one run: check 7.6
against 4.1, `--emit c` 12.0 against 6.2, native debug 16.1 against 11.7, release
31.7 against 22.0. So a copy costs 3 to 10 ms, 4,096 of them check in 27.4 s (about four
times as long as 1,024), and this limit is gone too.

**What replaces the limits.** They protected only from functions that ask for ever
larger types. Now a type argument nests at most 64 levels, and the compiler
follows one path of such a chain first, so a function that calls itself twice ends
there too and not after 2^64 copies (SPEC.md, "Copies without end"). Chains over
integers are refused at the definition (E181, E182). Known limit: `n` functions that
each call the next with two new types ask for 2^n copies, all of which end. The
compiler makes them, so such a program is slow to compile, not wrong.

**What the count cost.** The check of the limit walked all instances for each new one,
and so did the inference of type arguments. At 5,120 instances the compiler makes
58.3 million Python calls with both and 37.1 million without (cProfile, `check`).
