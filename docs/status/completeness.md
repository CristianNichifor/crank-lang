# Completeness: what Crank needs before self-hosting

Status: decided gate, 2026-12-11, approved by the owner. Statuses checked
2026-12-13 against batch 5 (#179, merged into `dev` as 35035ca7). What is
only in batch 6 (`feat/batch-6`) counts as **branch**. This page turns the gap inventory
([docs/status/language-gaps.md](language-gaps.md)) and the [roadmap](../../ROADMAP.md)
phases 2-5 into one checkable list.

**Rule: self-hosting (ROADMAP phase 6) starts only after every item in the
checklist below is met.** Until then the compiler stays in Python and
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
| F1 | Typed errors (slice T1) merged; `core:fs` and `core:io` return error enums | Fixes the error table before more library signatures (DESIGN-ORDER row 11) | **met**: #145, #158, #163, #170, #174. `core:fs`, `core:io` and `core:path` return enums; `try` on an allocating builtin gives `mem.Error` (SPEC.md, "Typed errors") |
| F2 | `core:option` `Option(T)`, used by map lookups | One optional shape instead of one per library (STDLIB-DESIGN X-2) | **met**: #162, `core/option.crk`, `map.find`. `Option(ref T)` is still E130 |
| F3 | Enum variants with named fields, and destructuring in match arms | AST and diagnostic payloads for a compiler | **met**: #165, `tests/pass/variant-fields.crk` |
| F4 | Labelled `break`/`continue`; call-site inference of comptime arguments | Parser and checker loops; generic calls without repeated type arguments | **met**: labels #146, inference #148 |
| F5 | `Drop` and `MustConsume`; a token whose close can fail can be closed | Phase 2 exit rule (LANGUAGE-GAPS section 8) | **met**: `Drop` and `MustConsume` #150; an unclosed `File` is E331 #167 |
| F6 | Explicit allocator arguments for every allocating intrinsic; `bounded` profile | MEMORY-DESIGN D3 and D5, phase 2 exit | partial: `bounded` profile and E740 #152; maps, sets and lists have `_in` forms that take an allocator. `buffer`, `buffer_fill`, `buffer_reserve`, `clone` and `slab_reserve` still take the system heap |
| F7 | `IO` and `Stream` read real handles at run time | ROADMAP phase 2 exit; fields are still erased (SPEC.md, "Errors, capabilities, and allocation") | partial: `File` and `Stream` carry real handles #149; the fields of `IO` are still erased (SPEC.md, "Host capability tokens") |
| F8 | Distinct types; `core:path` and `DirCap`/`FileCap` with directory listing; `Files` deprecated | Phase 3 file I/O; logic-flaw rows of LANGUAGE-GAPS 3.15 | partial: distinct types #144; `core:path`, `DirCap` and directory listing #156. Open: `FileCap`, writing below a `DirCap`, deprecating `Files` |
| F9 | Capability effects enforced, not only reported | LANGUAGE-GAPS 3.15 (E3) | **met**: `[permissions]` in `crank.toml`, E410 and E414, #178 (SPEC.md, "Permissions per library") |
| F10 | `core:fmt` format writer | Every tool prints diagnostics | **met**: `core:format` #151 |
| F11 | Narrow integers (`i8`, `i16`, `u16`); SPEC text for the numeric intrinsics | C layouts; phase 5 entry | **met**: `i8`, `i16`, `u16` and `int.*` for every width, #178 (SPEC.md, "Integer types" and "Integer functions"). Passing them to C is F15 |
| F12 | Stack-overflow trap R011, trap source locations, debug line mapping to `.crk` | A compiler written in Crank must be debuggable | partial: debug builds print code and `.crk` line on native and Wasm, with R011, #157 and #164. Open: debugger line mapping (`feat/debug-lines`, not merged); programs with C imports, release builds and worker threads end a stack overflow with a plain fault |
| F13 | Test filter, `traps Rxxx` tests, leak-checked test allocator | Library quality before self-host scale | **met**: `--filter` and `traps` #166; leak check per test #175 |
| F14 | Phase 4 exit: structured tasks with cancellation run in parallel natively and are defined on Wasm; thread-safe allocator variant | ROADMAP phase 4 | partial: tasks, cancellation and deadlines; parallel with `--threads N` on native, sequential on Wasm, thread-safe system heap (SPEC.md, "Structured tasks"). Open: spawn argument rules (C3) and a thread capability (C4) of docs/design/concurrency-design.md |
| F15 | Phase 5 exit: WASI with files (path_open, preopens) under Wasmtime in CI on both Wasm backends; C records in `extern`; one component world, after F21 | ROADMAP phase 5 | partial: WASI preview 1 standard streams, arguments, environment and files (`core:fs` and `core:dir` beneath the directory given as `.` or `/`, SPEC.md "Files under --wasi"), under Wasmtime in CI on both Wasm backends; no component world. C records behind pointers are in (SPEC.md, "base:c types"). **branch**, batch 6: every scalar, `char *`, system libraries |
| F16 | Per-target file variants for `core` modules | A WASI and a native `core:fs` | designed: language-gaps 4.7 (G7). `core:fs` needs none: one text, whose host calls each target serves |
| F17 | Diagnostic registry on `dev`, with a test that fails on a missing code | Stable codes before a second compiler emits them | **met**: registry in docs/design/design-order.md section 3, `tests/test_diagnostic_registry.py` #155 |
| F18 | The five showcase programs (section 4) build and agree on four backends | End-to-end proof that the pieces fit | partial: b `applications/log_summary` #171 and c `applications/config_check` #177 run on four backends. **branch**: a `applications/search` and d `applications/link_check`, which also run under Wasmtime in CI with one folder. e is open |
| F19 | Performance bar met (section 5) | Speed is a stated goal, not a later phase | partial: word-count (1.33x) and json (1.26x) are above 1.25x C on large input, run 49104860090 (section 5) |
| F20 | Specialisation limits (256 functions, 256 data instances) measured on a compiler-sized program | LANGUAGE-GAPS 3.2, X6 | open: both limits are still 256 (SPEC.md, "Static rules"); no measurement |
| F21 | Another language can call a Crank library with slices, records and errors: `export extern "C" fn`, then error enums across the border | Replacing a program step by step starts at a C symbol; decided ahead of components (docs/design/language-direction.md section 8, Q1) | **branch**, batch 6: C exports with slices, records and typed errors (SPEC.md, "C exports"; tests/test_c_exports.py, tests/test_c_export_errors.py); emitted C, static library and recipes (docs/guides/calling-crank.md); C types in imports (tests/test_c_types.py). Owned handles and a trap hook are left |
| F22 | An independent safety review: someone who did not write the checks attacks ownership, origins, cleanup and the `unsafe` border on four backends; no known hole is open, and each found one is a reject fixture | "Memory safe" is the main claim, and reviews of batch 5 still found holes | open: only reviews within the project so far (reject fixtures `view-drop-*`, `nested-view-*`, `const-table-for-*`, #179) |

## 2. Lanes

Four lanes, each working mostly on its own files. `crank_lang/frontend/frontend.py` and
SPEC.md are shared by lanes A to C, so only one lane's frontend PR is in
review at a time. Showcase tags: **a** to **e**, see section 4.

Done: A1-A5, A7, A8, B1, B2, B6, C2, C5, C6, D2 (range proof), D5, D7. Started: B4, C1,
C8, D1, D4, D6. The other steps are open. Section 1 has the evidence.

### Lane A: language core (`crank_lang/frontend/frontend.py`, SPEC.md grammar, `tests/reject`)

| Step | Work | Depends on | Reuse | Showcases |
| --- | --- | --- | --- | --- |
| A1 | Typed errors T1 | none | `feat/typed-errors` | a b c e |
| A2 | `core:option` `Option(T)`; map lookups return it | none | none | b c |
| A3 | Comptime argument inference | none | `feat/generics-g1`, then `feat/generics-g2` | b c |
| A4 | Labelled `break`/`continue` | none | none | a c |
| A5 | Named-field variants and destructuring (G3) | A1 | none | c |
| A6 | Typed errors T2: context and location on propagation | A1, A5 | none | c |
| A7 | Distinct types | none | none | a |
| A8 | Narrow integers; numerics SPEC text | none | none | |

### Lane B: memory and runtime safety (`crank_lang/backends/shared/backend_cleanup.py`, `crank_lang/semantics/ownership.py`, `base/drop.crk`, `crank_lang/backends/shared/resource_profile.py`, `runtime/c/c_runtime.h`)

| Step | Work | Depends on | Reuse | Showcases |
| --- | --- | --- | --- | --- |
| B1 | `Drop`, `MustConsume`, one destruction order | none | `feat/cleanup-s1` | e |
| B2 | `bounded` profile, E740 | none | `feat/profiles` | |
| B3 | Explicit allocator arguments for `buffer`, `buffer_fill`, `clone` | B1 | none | e |
| B4 | Debug line mapping; then R011 and trap locations (G5) | none | `feat/debug-lines` | d |
| B5 | Returnable and containable arenas; `Box` | B1, B3 | `feat/slab-niche` (layout evidence) | e |
| B6 | Thread-safe allocator variant | B3 | none | |

### Lane C: host, standard library, WASI (`core/*.crk`, `crank_lang/backends/c/os_host.py`, `crank_lang/backends/shared/wasi_target.py`, `crank_lang/backends/direct_wasm/wasi_os.py`, `crank_lang/backends/direct_wasm/direct_wasm_io.py`, `runtime/c/c_files_runtime.h`)

| Step | Work | Depends on | Reuse | Showcases |
| --- | --- | --- | --- | --- |
| C1 | `IO` and `Stream` read real handles | none | none | a b d |
| C2 | `core:path`, `DirCap`, `FileCap`, `open_dir`, `entries`, `open_read` | A7 for `SafePath` (a record stand-in can come first) | `docs/design-stdlib` section 4.1 | a e |
| C3 | Append, atomic `rename`, `fsync` | C2, A1 | none | e |
| C4 | WASI `path_open` and preopens mapped to `DirCap`; Direct Wasm float printing under `--wasi`; Wasmtime CI with file fixtures | C2 | `feat/direct-wasi-floats` | d (a on Wasm) |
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
| Memory safety | have in safe code; partial for `unsafe` | ownership and origins, also for views inside values (SPEC.md; docs/reference/stored-views.md); no independent review (F22); no aliasing or provenance text for `unsafe` | none | borrow checker | GC | checks in safe build modes | bounds checks | ARC, exclusivity |
| Error handling | have | error enums, `include`, `catch \|e\|` (SPEC.md, "Typed errors"); no source location on propagation | errno | `Result` | values | error sets | multiple returns | typed `throws` |
| Generics and traits | partial | static traits, bounds, associated types, defaults (SPEC.md, "Static traits"); inference #148; no `derive` or `dyn` | macros | full | type parameters | `comptime` | parametric polymorphism | protocols |
| Pattern matching | partial, by decision | wildcard, literal, range, named fields, one nesting level; no guards or match expressions (SPEC.md, "Enums and exhaustive matching") | `switch` | full | `switch` | `switch` with ranges | `switch` | full |
| Concurrency | partial | `task_scope`, cancellation, deadlines (SPEC.md); parallel with `--threads` on native only; `base:atomic` | threads | threads, async | goroutines | threads | threads | structured async, actors |
| I/O and filesystem | partial | streaming files, `core:path`, `DirCap`, directory listing (`core/fs.crk`, `core/dir.crk`); no append, seek, rename or file metadata | libc | `std::fs` | `os`, `io` | `std.fs.Dir` | `core:os` | Foundation |
| Networking | missing | LANGUAGE-GAPS 4.5 rule 5 | sockets | `std::net` | `net` | `std.net` | `core:net` | Network |
| FFI and C interop | partial | scalar and `[]u8` imports, `base:c` pointers, records behind them, callbacks, `.o`/`.a`/bitcode linking; in batch 6 more C types, and C exports with slices, records and typed errors (F21) | native | `extern`, bindgen | cgo | C import | `foreign` | Clang importer |
| WASI and components | partial | WASI preview 1 streams, arguments, environment, exit and files; one given directory, no Component Model | wasi-libc | WASI targets | `wasip1` | WASI target | WASI target | partial |
| Packaging and build | partial | `crank.toml` collections (`crank_lang/frontend/modules.py`); no lockfile (TOOLING-DESIGN T2-T4) | none | cargo | modules | build.zig | collections | SwiftPM |
| Language server | have | `crank lsp` (#136): diagnostics, hover, rename, completion, formatting | clangd | rust-analyzer | gopls | zls | ols | sourcekit-lsp |
| Formatter | have | `crank fmt`, `crank_lang/tooling/source_formatter.py`, format workflow | clang-format | rustfmt | gofmt | `zig fmt` | odinfmt | swift-format |
| Test runner | have | `test` blocks on four backends, `--filter`, `traps`, leak check (SPEC.md, "Tests"); no fuzzing or coverage | none | `cargo test` | `go test`, fuzzing | `zig test`, leak check | `core:testing` | XCTest |
| Debugger | partial | debug builds name the `.crk` line of a trap; emitted C built with `-g`, no mapping to `.crk` lines (`feat/debug-lines`); no DWARF from Direct Wasm | gdb | gdb, lldb | delve | lldb | debuggers via PDB/DWARF | lldb |
| Profiler | have | `crank profile --alloc / --functions / --compiler` | perf | perf | pprof | perf | external | Instruments |
| Standard library breadth | partial | map, set, list, pool, option, sort, text, parse, format, path, dir, fs, io, host; no process, net, random, JSON or regex module | libc | large | very large | large | large | large |
| Compile speed | missing | 0.75-0.94 s per native build against 0.06-0.29 s for C (run 49104860090, 2026-12-13) | fast | slow | very fast | slow | fast | slow |
| Portability and targets | partial | x86_64 and arm64 Linux in CI (`correctness.yml`), wasm32; no macOS, Windows or cross-target list | everywhere | tiered | many | cross by default | several | Apple, Linux |

## 4. Showcase programs

Each must build native and on both Wasm backends and agree on all four
backends (F18).

| Program | What it proves | Critical path |
| --- | --- | --- |
| a. `applications/search`: a sandboxed file search | `DirCap` and `Path`, directory walking, enforced effects | A1, A4, A7, C1, C2, C6 |
| b. Log summariser | maps, formatting, typed errors | A1, A2, C5, D1 |
| c. Config/JSON validator with line and column diagnostics | `match`, `Option`, typed errors with payloads | A1, A2, A5, A6, C5 |
| d. One program native and as a capability-gated Direct Wasm module under Wasmtime | WASI files through preopens, effects | B4, C1, C2, C4, C6 |
| e. Small persistent key-value store | arenas, handles, `Drop`, file I/O | A1, B1, B3, B5, C2, C3 |

## 5. Performance bar

- **Starter gate for "complete":** every workload in the competitor job is
  at most **1.25x C** natively (wall time in CI, confirmed by instructions
  under the count gate).
- **Target:** **1.0x C or better on every workload.** The starter gate does
  not change this target. It only decides when self-hosting may start.

**Wall time.** Competitor run 49104860090 (2026-12-13, `dev` at 35035ca7, after
batch 5): medians of 5 rounds (config-arena 3) on one noisy shared runner, so
direction only. Native is process time, Wasm is guest time. A new run starts
with `gh workflow run "benchmark competitors" --ref dev`.

| Workload | Native vs C, medium | Native vs C, large | Direct vs Clang Wasm, medium | Direct vs Clang Wasm, large | Next lever |
| --- | ---: | ---: | ---: | ---: | --- |
| nbody | 1.06x | 0.97x | 1.04x | 0.74x | none |
| config-arena | 1.06x | 0.97x | 1.09x | 0.78x | none |
| expressions | 1.26x | 1.00x | 1.16x | 0.97x | none |
| packets | 1.21x | 1.09x | 0.92x | 0.80x | none |
| group-by | 1.15x | 1.13x | 1.28x | 1.29x | D1, D3 |
| sort | 1.00x | 1.14x | 1.13x | 1.36x | D3 |
| binary-trees | 1.20x | 1.20x | 1.12x | 1.08x | handles or arena pointers (B5) |
| json | 1.24x | **1.26x** | 1.00x | 1.01x | D2 |
| word-count | 1.29x | **1.33x** | 0.99x | 1.25x | wall-time profile, D1 |

The config-arena Wasm columns are the first call; the fourth call is 1.16x on
medium and 0.95x on large. On medium, expressions, packets, nbody, json and
config-arena run for about 1 ms, so process start weighs on the ratio.

**Instructions.** They do not show page faults and cache misses, so they do not
settle the starter gate: word-count on large input needs 0.78x the instructions
of C (201.9 against 259.0 million, local count at 4fcb7c77) but 1.33x its time.
Cachegrind run 49101125713 (#179 at 541c3391, medium input) has packets at
0.891x, nbody at 0.924x, expressions at 0.976x, word-count at 1.081x and
binary-trees at 1.150x. The other workloads are not in that job.

**Build time**, full command with warm caches, same competitor run. It is not
part of the starter gate (D4); the compiler has its own instruction gate,
`compiler throughput` (#175, docs/guides/ci.md).

| Build | Eight programs | config-arena |
| --- | ---: | ---: |
| Crank native, release | 0.75-0.87 s | 0.94 s |
| Crank Direct Wasm | 0.62-0.78 s | 0.91 s |
| Crank Clang Wasm | 0.74-0.86 s | 0.93 s |
| C | 0.06-0.11 s | 0.29 s |
| Rust | 0.12-0.21 s | 0.40 s |
| Go | 0.03 s | 0.03 s |
| Zig | 9.9-11.6 s | 11.7 s |
