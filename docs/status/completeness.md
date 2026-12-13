# Completeness: what Crank needs before self-hosting

Status: decided gate, 2026-12-11, approved by the owner. Checklist statuses
re-measured 2026-12-12 against `origin/dev` at c5f8b181 (#149); sections 2, 3
and 5 still describe 6430d82b (#141). This page turns the gap inventory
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
| F1 | Typed errors (slice T1) merged; `core:fs` and `core:io` return error enums | Fixes the error table before more library signatures (DESIGN-ORDER row 11) | partial: `catch \|e\|`, `include`, `fs.Error`, `io.Error` and `parse.Error` are in (wave 2 W1, W2, W7). The allocating intrinsics, `arena` and `core:path` still fail with strings, so a function with a typed error cannot open an arena |
| F2 | `core:option` `Option(T)`, used by map lookups | One optional shape instead of one per library (STDLIB-DESIGN X-2) | done in wave 2 W3: `core:option`, `map.find`, and arms that omit type arguments; `Option(ref T)` is open |
| F3 | Enum variants with named fields, and destructuring in match arms | AST and diagnostic payloads for a compiler | designed: LANGUAGE-GAPS 4.3 (G3); wave 2 W4 |
| F4 | Labelled `break`/`continue`; call-site inference of comptime arguments | Parser and checker loops; generic calls without repeated type arguments | **met**: labels #146, inference #148 |
| F5 | `Drop` and `MustConsume`; a token whose close can fail can be closed | Phase 2 exit rule (LANGUAGE-GAPS section 8) | partial: `Drop`, `MustConsume` #150; `core.fs` `File` uses neither, so an unclosed file compiles and leaks its handle; wave 2 W6 |
| F6 | Explicit allocator arguments for every allocating intrinsic; `bounded` profile | MEMORY-DESIGN D3 and D5, phase 2 exit | partial: `bounded` profile and E740 #152; `buffer`, `clone` still implicit |
| F7 | `IO` and `Stream` read real handles at run time | ROADMAP phase 2 exit; fields are still erased (SPEC.md, "Errors, capabilities, and allocation") | partial: `File` and stdin streams carry real handles #149; `IO` fields still erased |
| F8 | Distinct types; `core:path` and `DirCap`/`FileCap` with directory listing; `Files` deprecated | Phase 3 file I/O; logic-flaw rows of LANGUAGE-GAPS 3.15 | partial: distinct types #144; `core:path`, `DirCap`, directory listing open; wave 2 W6 |
| F9 | Capability effects enforced, not only reported | LANGUAGE-GAPS 3.15 (E3) | designed: docs/design/capability-effects-design.md |
| F10 | `core:fmt` format writer | Every tool prints diagnostics | **met**: `core.format` writer #151 |
| F11 | Narrow integers (`i8`, `i16`, `u16`); SPEC text for the numeric intrinsics | C layouts; phase 5 entry | done: the types on every backend (SPEC.md, "Integer types"), `int.*` (SPEC.md, "Integer functions"), `bytes.read_le` and the others, and C calls (tests/test_c_types.py) |
| F12 | Stack-overflow trap R011, trap source locations, debug line mapping to `.crk` | A compiler written in Crank must be debuggable | partial: the interpreter reports code and location; native and Wasm report neither, and overflow is a raw SIGSEGV; `feat/debug-lines` has line mapping, unmerged; wave 2 W5 |
| F13 | Test filter, `traps Rxxx` tests, leak-checked test allocator | Library quality before self-host scale | designed: LANGUAGE-GAPS 4.8 (G6); wave 2 W8 |
| F14 | Phase 4 exit: structured tasks with cancellation run in parallel natively and are defined on Wasm; thread-safe allocator variant | ROADMAP phase 4 | partial: C1, C2 and deadlines in SPEC.md; `--threads` native only |
| F21 | Another language can call a Crank library with slices, records and errors: `export extern "C" fn`, then error enums across the border | Replacing a program step by step starts at a C symbol; decided ahead of components (docs/design/language-direction.md section 8, Q1) | designed: slices, records and scalars first, errors after them |
| F15 | Phase 5 exit: WASI with files (path_open, preopens) under Wasmtime in CI on both Wasm backends; C records in `extern`; one component world, after F21 | ROADMAP phase 5 | partial: WASI preview 1 stdio and exit only (`crank_lang/backends/shared/wasi_target.py`); C records, every scalar, `char *` and system libraries in `extern` (SPEC.md, "Native scalar C imports") |
| F16 | Per-target file variants for `core` modules | A WASI and a native `core:fs` | designed: LANGUAGE-GAPS 4.7 (G7) |
| F17 | Diagnostic registry on `dev`, with a test that fails on a missing code | Stable codes before a second compiler emits them | partial: the registry is on `dev` (docs/design/design-order.md section 3), no test guards it; E102, E105 and E191 are documented nowhere; wave 2 W0 |
| F18 | The five showcase programs (section 4) build and agree on four backends | End-to-end proof that the pieces fit | open; b is `applications/log_summary`, c is `applications/config_check` |
| F19 | Performance bar met (section 5) | Speed is a stated goal, not a later phase | partial: four workloads above 1.25x C |
| F20 | Specialisation limits (256 functions, 256 data instances) measured on a compiler-sized program | LANGUAGE-GAPS 3.2, X6 | open |

## 2. Lanes

Four lanes, each working mostly on its own files. `crank_lang/frontend/frontend.py` and
SPEC.md are shared by lanes A to C, so only one lane's frontend PR is in
review at a time. Showcase tags: **a** to **e**, see section 4.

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
| D1 | Map key buffer (#131); choose a Swiss-table map or seeded hashing on the count gate | none | #131, `perf/swiss-map-3`, `perf/seeded-hash-2` | b |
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
| Memory safety | have in safe code; partial for `unsafe` | ownership and origins (SPEC.md); `base:c` pointers (SPEC.md, "base:c types, pointers and callbacks"); no aliasing or provenance text | none | borrow checker | GC | checks in safe build modes | bounds checks | ARC, exclusivity |
| Error handling | partial | string `!T` (SPEC.md); typed errors on a branch | errno | `Result` | values | error sets | multiple returns | typed `throws` |
| Generics and traits | partial | static traits, bounds, associated types, defaults (SPEC.md, "Static traits"); no inference, `derive` or `dyn` | macros | full | type parameters | `comptime` | parametric polymorphism | protocols |
| Pattern matching | partial, by decision | wildcard, literal, range, one nesting level; no guards or match expressions (SPEC.md, "Enums and exhaustive matching") | `switch` | full | `switch` | `switch` with ranges | `switch` | full |
| Concurrency | partial | `task_scope`, cancellation, deadlines (SPEC.md); `--threads` native only; `base:atomic` | threads | threads, async | goroutines | threads | threads | structured async, actors |
| I/O and filesystem | partial | `core/fs.crk`: whole-file read and write by byte path; no directories, append, seek or rename | libc | `std::fs` | `os`, `io` | `std.fs.Dir` | `core:os` | Foundation |
| Networking | missing | LANGUAGE-GAPS 4.5 rule 5 | sockets | `std::net` | `net` | `std.net` | `core:net` | Network |
| FFI and C interop | partial | scalar and `[]u8` imports, `base:c` pointers and callbacks, `.o`/`.a`/bitcode linking; no C records in signatures | native | `extern`, bindgen | cgo | C import | `foreign` | Clang importer |
| WASI and components | partial | WASI preview 1 stdio and exit (`crank_lang/backends/shared/wasi_target.py`); no files, no Component Model | wasi-libc | WASI targets | `wasip1` | WASI target | WASI target | partial |
| Packaging and build | partial | `crank.toml` collections (`crank_lang/frontend/modules.py`); no lockfile (TOOLING-DESIGN T2-T4) | none | cargo | modules | build.zig | collections | SwiftPM |
| Language server | have | `crank lsp` (#136): diagnostics, hover, rename, completion, formatting | clangd | rust-analyzer | gopls | zls | ols | sourcekit-lsp |
| Formatter | have | `crank fmt`, `crank_lang/tooling/source_formatter.py`, format workflow | clang-format | rustfmt | gofmt | `zig fmt` | odinfmt | swift-format |
| Test runner | partial | `test` blocks on four backends; no filter, trap tests or leak check | none | `cargo test` | `go test`, fuzzing | `zig test`, leak check | `core:testing` | XCTest |
| Debugger | partial | emitted C built with `-g`; no mapping to `.crk` lines yet (`feat/debug-lines`); no DWARF from Direct Wasm | gdb | gdb, lldb | delve | lldb | debuggers via PDB/DWARF | lldb |
| Profiler | have | `crank profile --alloc / --functions / --compiler` | perf | perf | pprof | perf | external | Instruments |
| Standard library breadth | partial | map, set, sort, pool, text, interning, fs, io, host; no path, process, net, random, JSON or regex | libc | large | very large | large | large | large |
| Compile speed | missing | about 1.0 s per native build against 0.09-0.15 s for C (ROADMAP) | fast | slow | very fast | slow | fast | slow |
| Portability and targets | partial | x86_64 and arm64 Linux in CI (`correctness.yml`), wasm32; no macOS, Windows or cross-target list | everywhere | tiered | many | cross by default | several | Apple, Linux |

## 4. Showcase programs

Each must build native and on both Wasm backends and agree on all four
backends (F18).

| Program | What it proves | Critical path |
| --- | --- | --- |
| a. `crank-grep`: a sandboxed file search | `DirCap` and `Path`, directory walking, enforced effects | A1, A4, A7, C1, C2, C6 |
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

Standing in CI run 48815845550 (`dev` at 26269ac, shared runner, one
noisy run, direction only; ROADMAP.md):

| Workload | Native vs C | Direct Wasm vs Clang Wasm | Next lever |
| --- | ---: | ---: | --- |
| packets | 0.84x | 0.90x | none |
| config-arena | 0.99x | 0.83x | warm Wasm not re-measured |
| binary-trees | 1.01x | 1.21x | handles or arena pointers (B5) |
| nbody | 1.04x | 0.50x | re-measure at `-O3` |
| expressions | 1.05x | 0.98x | stdin path |
| sort | 1.39x | 1.34x | D3 |
| group-by | 1.43x | 1.07x | D1, D3; #138 tuned it after this run |
| word-count | 1.45x | 1.08x | D1 (#131: 0.971x C by instructions, local) |
| json | 1.90x | 0.97x | D2: 1.10x C by instructions locally; the digit-loop overflow checks are 7% of that |

On json the gap between instructions (1.10x) and wall time (1.90x) points
at costs instructions do not show, such as page faults and cache misses.
This is an inference, not a measurement. Build time (about 1.0 s per native
build against 0.1 s for C) is tracked under D4; it is not part of the
starter gate.

## 6. Wave 2: errors you can handle, traps you can read

Prepared 2026-12-12 against c5f8b181. Not started.

Theme: wave 1 added typed errors, `Drop`, handles and a format writer, but a
program cannot yet act on an error, name an absent value, or say why it
stopped. Each is a basic ability in C, Rust, Go, Zig and Odin. Wave 2 closes
those and ends with showcase b running on four backends.

### 6.1 Probe results

Each row is a small program run on 2026-12-12 at c5f8b181. The trap rows were
also run on Go 1.27.4, rustc 1.99.0 and Zig 0.17.1 (overflow not run on Zig).
Other statements about those languages are **(general knowledge)**.

| Probe | Crank today | Competitors | Task |
| --- | --- | --- | --- |
| Bind or match a caught error (`catch \|e\|`) | E002; `catch` only substitutes a fallback | all can inspect an error | W1 |
| `try` an `A!T` inside a `B!T` function | E311, with no conversion form to use instead | Rust `From`, Zig set coercion | W2 |
| `Option` | users declare their own; arms must repeat the type, `Option(i32).Some(v)`; `Option(ref T)` is E130 | Rust, Zig, Swift built in | W3 |
| `map.set` with an owning value | E160 reported inside `core/map.crk:200`, not at the call; `map.add` works | all allow overwrite | W3 |
| Enum variant with named fields | E002 | Rust, Swift, Zig (struct payload) | W4 |
| Index out of bounds, native | SIGILL, exit 132, no message, in debug and release | Go, Rust, Zig print the index, the length and a location or trace | W5 |
| Unbounded recursion, native | SIGSEGV, exit 139, no message | Go and Rust name the stack overflow | W5 |
| Recursion 500 deep | interpreter R001 (limit 100); native, Clang Wasm and Direct Wasm pass | not applicable: a backend disagreement | W5 |
| `File` never closed | compiles, no diagnostic | Rust closes on drop | W6 |
| List a directory; build `core:fs` with `--wasi` | no API; E215 | all have both | W6, later |
| Parse an integer from text | no function in `core` | all have it | W7 |
| Expected-trap test, test filter | E002; no flag | Go, Rust and Zig filter; Rust `should_panic` | W8 |
| `i8`, `i16`, `u16`; `int.*` on them, `u8` and `usize` | done | all have them | done |
| `Buffer(str)` | done: `str` is an element type, also inside records and enums | all have it | done |
| Sort with a comparator | done: `core:sort_by`, with `unstable_owned` for elements that own storage | all have it | done |

### 6.2 Tasks

One branch, worktree and pull request each, into `dev`. Effort is an
**estimate**. "Frontend" marks tasks that edit `crank_lang/frontend/frontend.py`; those are
reviewed one at a time, in the order listed.

| Task | Content | Exit | Frontend | Effort | Depends on |
| --- | --- | --- | --- | --- | --- |
| W0 registry test | A test that fails when a code in the tree is missing from the registry; add E102, E105, E191 | removing a registry row fails the test | no | S | none |
| W1 bind errors (T3) | `catch \|e\|` for `E!T` (enum value) and `!T` (`str`); `error_message`, `error_name`; E314 | the probe passes on four backends; existing Direct Wasm output byte-identical | yes | M | none |
| W2 compose errors (T4 and the T6 bridge) | `include`; `try` of `E!U` in a `!T` function with W311 | same-type `try` count unchanged; failure path adds one add | yes | M | W1 |
| W3 `Option(T)` | `core:option`; arms may omit type arguments when the scrutinee type is known; `map.find` for copyable values; `map.set` drops the old owning value | word-count and group-by counts do not rise | yes | M | none |
| W4 named-field variants (G3) | declaration, construction, destructuring in arms; E752-E754 | layout JSON identical to the single-record form | yes | M | none |
| W5 traps | debug builds print code and `.crk` line on native and Wasm; R011 on four backends; interpreter depth limit raised to agree with the compiled backends; redo `feat/debug-lines` (conflicts in `crank_lang/backends/c/backend.py`) | every `tests/trap` fixture reports the same code on four backends; release builds unchanged in size and count | no | M | none |
| W6 paths and directories | `core:path`, `DirCap`, `FileCap`, `entries`, `open_read` beneath a directory; an unclosed `File` is an error | escape attempts (`..`, absolute, symlink, NUL) fail on every backend with file support | small: let `MustConsume` accept host tokens (E334 today) | L, two PRs | none |
| W7 typed library | `fs.Error`, `io.Error`; new `core:parse` for integers and bool | program output byte-identical | no | M | W2, W6 |
| W8 test runner | `--filter`; `test "x" traps R004` | a `traps R004` test passes on four backends | yes | S | W5 |
| W9 showcase b | log summariser: file argument, parse, `Option` lookups, formatted table, typed errors; in CI with a count-gate row | same output on four backends (stdin on Wasm) | no | S | W1-W3, W7 |

### 6.3 Order

| Stage | In parallel |
| --- | --- |
| 1 | W1, W5, W6, W0 |
| 2 | W2, W3, W8 |
| 3 | W4, W7 |
| 4 | W9 |

W1 goes first because W2, W7 and W9 all need it: typing `core:fs` before
errors can be bound or bridged would break every `!T` caller with E311.

### 6.4 Left for wave 3

- WASI files and per-target core files (F15, F16): they map preopens to
  `DirCap`, so W6 fixes the shape first.
- Enforced capability effects (F9): need the W6 capability types.
- Narrow integers (F11): no showcase needs them; C records in `extern` do.
- Explicit allocators for `buffer` and `clone` (F6): touches every library
  signature, so after W7.
- The register ABI for `E!T` (T2): performance, after the foundation waves.
- Release-build trap locations.

### Wave 3

- slice.chunks (`views.chunks(values, size)` in `core/views.crk`): read-only pieces of a slice, last one shorter, size 0 traps R010; on four backends; native +3.8% instructions against an index loop, Direct Wasm +2.5%, Clang Wasm -10%. Branch feat/slice-chunks.
- Leak check (F13, D5): `crank test` fails a test that ends with more live allocations than it began with, on four backends (SPEC.md "Tests"); done in `feat/test-leaks`.
- D4 compiler-throughput gate (`feat/compiler-throughput-gate`): `tools/bench/bench_changed.py --suites compiler-throughput` counts executed instructions of the Python compiler per source line for `check`, C emission and Direct Wasm emission, base against candidate; 2% limit, a rise is accepted by a line in `benchmarks/compiler-throughput/accepted.txt`; job `compiler throughput` (docs/guides/ci.md).
