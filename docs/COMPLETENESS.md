# Completeness: what Crank needs before self-hosting

Status: decided gate, 2026-12-11, approved by the owner. Measured against
`origin/dev` at 6430d82b (#141). This page turns the gap inventory
([LANGUAGE-GAPS.md](LANGUAGE-GAPS.md)) and the [roadmap](../ROADMAP.md)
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
| F1 | Typed errors (slice T1) merged; `core:fs` and `core:io` return error enums | Fixes the error table before more library signatures (DESIGN-ORDER row 11) | branch: `feat/typed-errors` |
| F2 | `core:option` `Option(T)`, used by map lookups | One optional shape instead of one per library (STDLIB-DESIGN X-2) | designed: `docs/design-stdlib` |
| F3 | Enum variants with named fields, and destructuring in match arms | AST and diagnostic payloads for a compiler | designed: LANGUAGE-GAPS 4.3 (G3) |
| F4 | Labelled `break`/`continue`; call-site inference of comptime arguments | Parser and checker loops; generic calls without repeated type arguments | partial: inference on `feat/generics-g1`, `feat/generics-g2`; labels open |
| F5 | `Drop` and `MustConsume`; a token whose close can fail can be closed | Phase 2 exit rule (LANGUAGE-GAPS section 8) | branch: `feat/cleanup-s1` |
| F6 | Explicit allocator arguments for every allocating intrinsic; `bounded` profile | MEMORY-DESIGN D3 and D5, phase 2 exit | partial: host reads take `mut Allocator` (#134); `buffer`, `clone` implicit (SPEC.md, "There is no user allocator interface yet"); `bounded` on `feat/profiles` |
| F7 | `IO` and `Stream` read real handles at run time | ROADMAP phase 2 exit; fields are still erased (SPEC.md, "Errors, capabilities, and allocation") | open |
| F8 | Distinct types; `core:path` and `DirCap`/`FileCap` with directory listing; `Files` deprecated | Phase 3 file I/O; logic-flaw rows of LANGUAGE-GAPS 3.15 | designed: DISTINCT-TYPES-DESIGN.md, CAPABILITY-EFFECTS-DESIGN.md |
| F9 | Capability effects enforced, not only reported | LANGUAGE-GAPS 3.15 (E3) | designed: CAPABILITY-EFFECTS-DESIGN.md |
| F10 | `core:fmt` format writer | Every tool prints diagnostics | branch: `feat/format-f2` |
| F11 | Narrow integers (`i8`, `i16`, `u16`); SPEC text for the numeric intrinsics | C layouts; phase 5 entry | partial: intrinsics in `frontend.py` (`INT_BINARY_INTRINSICS`, `INT_UNARY_INTRINSICS`); types designed in NUMERICS-DESIGN.md |
| F12 | Stack-overflow trap R011, trap source locations, debug line mapping to `.crk` | A compiler written in Crank must be debuggable | partial: line mapping on `feat/debug-lines`; R011 designed (LANGUAGE-GAPS 4.6) |
| F13 | Test filter, `traps Rxxx` tests, leak-checked test allocator | Library quality before self-host scale | designed: LANGUAGE-GAPS 4.8 (G6) |
| F14 | Phase 4 exit: structured tasks with cancellation run in parallel natively and are defined on Wasm; thread-safe allocator variant | ROADMAP phase 4 | partial: C1, C2 and deadlines in SPEC.md; `--threads` native only |
| F15 | Phase 5 exit: WASI with files (path_open, preopens) under Wasmtime in CI on both Wasm backends; C records in `extern`; one component world | ROADMAP phase 5 | partial: WASI preview 1 stdio and exit only (`wasi_target.py`) |
| F16 | Per-target file variants for `core` modules | A WASI and a native `core:fs` | designed: LANGUAGE-GAPS 4.7 (G7) |
| F17 | Diagnostic registry on `dev`, with a test that fails on a missing code | Stable codes before a second compiler emits them | branch: `docs/design-order` (G0) |
| F18 | The five showcase programs (section 4) build and agree on four backends | End-to-end proof that the pieces fit | open |
| F19 | Performance bar met (section 5) | Speed is a stated goal, not a later phase | partial: four workloads above 1.25x C |
| F20 | Specialisation limits (256 functions, 256 data instances) measured on a compiler-sized program | LANGUAGE-GAPS 3.2, X6 | open |

## 2. Lanes

Four lanes, each working mostly on its own files. `frontend.py` and
SPEC.md are shared by lanes A to C, so only one lane's frontend PR is in
review at a time. Showcase tags: **a** to **e**, see section 4.

### Lane A: language core (`frontend.py`, SPEC.md grammar, `tests/reject`)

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

### Lane B: memory and runtime safety (`backend_cleanup.py`, `ownership.py`, `base/drop.crk`, `resource_profile.py`, `c_runtime.h`)

| Step | Work | Depends on | Reuse | Showcases |
| --- | --- | --- | --- | --- |
| B1 | `Drop`, `MustConsume`, one destruction order | none | `feat/cleanup-s1` | e |
| B2 | `bounded` profile, E740 | none | `feat/profiles` | |
| B3 | Explicit allocator arguments for `buffer`, `buffer_fill`, `clone` | B1 | none | e |
| B4 | Debug line mapping; then R011 and trap locations (G5) | none | `feat/debug-lines` | d |
| B5 | Returnable and containable arenas; `Box` | B1, B3 | `feat/slab-niche` (layout evidence) | e |
| B6 | Thread-safe allocator variant | B3 | none | |

### Lane C: host, standard library, WASI (`core/*.crk`, `os_host.py`, `wasi_target.py`, `wasi_os.py`, `direct_wasm_io.py`, `c_files_runtime.h`)

| Step | Work | Depends on | Reuse | Showcases |
| --- | --- | --- | --- | --- |
| C1 | `IO` and `Stream` read real handles | none | none | a b d |
| C2 | `core:path`, `DirCap`, `FileCap`, `open_dir`, `entries`, `open_read` | A7 for `SafePath` (a record stand-in can come first) | `docs/design-stdlib` section 4.1 | a e |
| C3 | Append, atomic `rename`, `fsync` | C2, A1 | none | e |
| C4 | WASI `path_open` and preopens mapped to `DirCap`; Direct Wasm float printing under `--wasi`; Wasmtime CI with file fixtures | C2 | `feat/direct-wasi-floats` | d (a on Wasm) |
| C5 | `core:fmt` | none | `feat/format-f2` | b c |
| C6 | Enforced capability effects in `function_effects.py` | C2 | none | a d |
| C7 | Clock, random and environment tokens (G9); file variants (G7) | C1 | none | |
| C8 | C records in `extern`; one component world | A8 | none | |

### Lane D: performance, build and tests (`core/map.crk`, backend performance passes, `native_build.py`, benchmark scripts, `crank test`)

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
| WASI and components | partial | WASI preview 1 stdio and exit (`wasi_target.py`); no files, no Component Model | wasi-libc | WASI targets | `wasip1` | WASI target | WASI target | partial |
| Packaging and build | partial | `crank.toml` collections (`modules.py`); no lockfile (TOOLING-DESIGN T2-T4) | none | cargo | modules | build.zig | collections | SwiftPM |
| Language server | have | `crank lsp` (#136): diagnostics, hover, rename, completion, formatting | clangd | rust-analyzer | gopls | zls | ols | sourcekit-lsp |
| Formatter | have | `crank fmt`, `source_formatter.py`, format workflow | clang-format | rustfmt | gofmt | `zig fmt` | odinfmt | swift-format |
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
