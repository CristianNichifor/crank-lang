# Tooling and self-hosting plan

Status: design only (2026-12-10). No compiler change accompanies this note.
Scope: language server, formatter, package manager and lockfile, debug info,
documentation generator, and the self-hosted compiler path (ROADMAP phase 6).
Every slice below obeys the ROADMAP standing rule: a gating benchmark under the
count gate and differential tests on the interpreter, native C, Clang Wasm and
Direct Wasm, with zero cost when unused.

## What exists today (read for this plan)

| Piece | Where | Relevance |
| --- | --- | --- |
| Lossless lexer | `frontend.py` `lex`, `Parser.lossless` | Every byte is a token with start/end/line/col: the formatter and LSP positions build on it |
| Diagnostics | `frontend.Diagnostic` (code, message, token, hint), `Fault` | One token per diagnostic; `uni.py check --json` already emits them |
| AST | `frontend.Node` (kind, token, children, attrs), `Node.dump` | Every node keeps its source token; go-to-definition and hover need nothing new in the AST |
| Parse reuse | `modules.ParseCache` ([FRONTEND-CACHE](FRONTEND-CACHE.md)) | SHA-256 keyed, snapshot-copied ASTs per module |
| Semantic reuse | `semantic_session.SemanticSession.compile`, `_verified_reuse` ([profile](SEMANTIC-SESSION-PROFILE.md), [benchmark](SEMANTIC-SESSION-BENCHMARK.md)) | Whole-program checked IR reused on an unchanged program; any edit is a full miss |
| Module loader | `modules.ModuleLoader`, `resolve_import`, `bundled_core` | Relative imports plus bundled `core.*`; no external packages |
| IR | `ir.Lowerer`, `ir.lower`, `ProgramIR` | Carries no source positions today: debug info must add them |
| Native | `backend.CBackend`, `backend.build`, `native_build.build_objects` (content-keyed object cache) | C through clang; ~0.6 s build, mostly clang |
| Direct Wasm | `direct_wasm.DirectWasmBackend`, `FunctionEmitter`, `wasm_binary` | Writes the binary itself; no custom sections besides what the runtime needs |
| CLI | `uni.py main`: run, check, test, ast, tokens, ir, effects, build, call, verify, playground | `playground.py` is a JSON-over-HTTP precursor of an editor protocol |
| Self-hosted slices | `selfhost/lexer.uni` (120 lines), `selfhost/parser.uni` (472 lines) ([lexer](SELFHOST-LEXER.md), [parser](SELFHOST-PARSER.md)) | Bounded ASCII lexer with oracle test against `frontend.lex`; scalar-subset parser with E900 for unsupported forms |

There is no self-hosted checker yet (no SELFHOST-CHECKER.md).

## 1. Language server (`uni.py lsp`)

**Shape.** A stdio LSP 3.17 server in Python, one `SemanticSession` per
server process (the session is single-threaded and one per interpreter, which
fits an LSP server's one request loop). Supported requests, in order:
`textDocument/publishDiagnostics`, `definition`, `hover`,
`documentSymbol`, `formatting` (delegates to section 2).

**Unsaved buffers.** `ModuleLoader` reads files. The server adds an
overlay map (path -> text) consulted before disk; the overlay text is hashed
like disk text, so `ParseCache` and `SemanticSession` keys
stay content keys and an overlay never poisons a disk entry.

**Diagnostics.** Reuse `Diagnostic` unchanged: LSP range = token
`line/col` to `col + len(text)`; `code` -> LSP `code`,
`hint` -> related information. Checking stops at the first `Fault`
in several passes today; the server reports what the compiler reports and
does not invent recovery.

**Definition and hover.** The checker already resolves every name to a
binding (`frontend.Binding`, which holds type and mutability but not the
declaring token) and every expression to a `Ty`.
Add an opt-in *index sink* to `Checker` (like the existing
`_identity_sink` in `modules._parse_module`): when present, record
`(use token span) -> (definition token, Ty string, doc comment)`. When
absent, the checker does not branch on it in hot loops (one `None` check
per resolved name), and the CLI never passes it.

**Latency gap, stated.** A semantic hit requires an unchanged whole program,
so every keystroke is a miss and costs a full check. The plan accepts this for
slice 1 and measures it. Per-module semantic reuse is a separate, later
change built on [semantic identities](SEMANTIC-IDENTITIES.md) and
[dependency summary sharing](DEPENDENCY-SUMMARY-SHARING.md).

**Compared.** rust-analyzer is a separate incremental (salsa) engine and
drifts from rustc; zls likewise re-implements Zig analysis; gopls drives the
real `go/types` checker. Crank follows gopls: the LSP calls the real
checker, so there is one meaning and no second analyser to keep in step.

## 2. Formatter (`uni.py fmt`)

**Rule.** One canonical layout, no options (gofmt, zig fmt). The formatter
prints from the lossless token stream plus the AST's nesting, so comments
and blank lines (collapsed to at most one) survive by construction.

**Contract.** `fmt` is accepted only if, for every test fixture:
(a) `lex(fmt(s))` equals `lex(s)` after dropping whitespace tokens,
(b) `fmt(fmt(s)) == fmt(s)`, (c) lowered IR of `fmt(s)` equals that of
`s` (`ProgramIR.dump`). A file with a lexical or parse error is left
unchanged and the diagnostic is printed.

```
fn add(a:i32,b:i32)->i32{return a+b}    // before
fn add(a: i32, b: i32) -> i32 {         // after
    return a + b
}
```

`uni.py fmt --check` exits 1 on any difference, for CI.

## 3. Packages, modules and the lockfile

**Manifest** `crank.toml` (TOML v1.0, as Cargo):

```toml
[package]
name = "config"
version = "0.1.0"            # SemVer 2.0.0
[dependencies]
utf8 = { git = "https://git.example/utf8", rev = "3ddf8b8" }
local = { path = "../local" }
```

**Import syntax.** Unchanged. A dependency name becomes an import root
next to `core`: `import utf8.decode.{next}`. Resolution order in
`resolve_import`: relative module, declared dependency, bundled
`core.*`. A name that matches both a relative module and a dependency is
rejected rather than shadowed.

**Lockfile** `crank.lock`: every package's resolved commit and the
SHA-256 of each source file it contributes, written only by
`uni.py deps lock`. Builds never fetch and never resolve versions; they
read the lockfile and verify the hashes, as foreign objects are already
"content-pinned and hashed before linking". No build scripts and no code runs
at fetch time (contrast Cargo `build.rs`, Zig `build.zig`). One version
per package name in a build (Go's minimal version selection is the target
algorithm once ranges exist; slice 1 accepts exact revisions only).

**New diagnostics** (E800-E819 is the tooling range in the registry of
docs/DESIGN-ORDER.md, branch `docs/design-order`).
- E801 unknown dependency in an import (no manifest entry).
- E802 lockfile missing, stale, or a file hash differs (lists the path).
- E803 a dependency name collides with a relative module or `core`.
- E804 two versions of one package requested.
- E805 a dependency uses `unsafe` or a foreign import without
  `allow-unsafe = true` on that dependency in the root manifest.

**Interaction.** Module privacy (E204/E206/E207) is unchanged: a package is a
set of modules with the existing per-module identity, so qualified private
names stay unforgeable. Capabilities: a dependency's functions still need
`using IO`; E805 makes unsafe use by dependencies visible at the root.
Comptime generics specialise in the importing program as today; the
lockfile pins their source, so specialisations are reproducible.

## 4. Debug information

**Prerequisite.** `ir.Lowerer` drops positions. Add an optional
`loc: (file_id, line, col)` to IR statements and calls, filled from the
AST token. It is not part of `ProgramIR` equality or the semantic
fingerprint, so caches and `--max-count-increase` are unaffected.

**Native (DWARF via C).** With `uni.py build --debug`, `CBackend`
emits `#line N "file.uni"` before each statement and clang gets
`-g`; DWARF line tables then map to Crank source (the approach of Nim and
early C++ front ends). Local names keep their Crank spelling where the C name
is not mangled; mangled ones get a `DW_AT_name` fix-up only if gdb
testing shows it is needed. Optimisation level is not changed by `--debug`
(-O3 with -g, like Rust's `debug = true` in release).

**Clang Wasm.** The same `#line` + `-g` produces DWARF custom
sections that Chrome DevTools' DWARF extension reads.

**Direct Wasm.** Emit DWARF 5 `.debug_line` (and a minimal
`.debug_info` with one subprogram per function) as custom sections from
`FunctionEmitter`, using code-section byte offsets per the
WebAssembly tool-conventions DWARF document. Also emit the standard
`name` section (function and local names), which is cheap and already
useful in V8 stack traces. A source map is not used: it has no notion of
locals.

**Interpreter.** Already source-level; traps report the token. The test plan
checks that a trap's file:line is the same on all four backends.

**Cost.** Off by default. With `--debug`, executed instructions must be
identical (`#line` and custom sections do not change code); only artifact
size grows. `bench_changed.py` confirms the count is unchanged.

## 5. Documentation generator (`uni.py doc`)

`///` comments attach to the next declaration (today lexed as ordinary comments and kept in the lossless stream; no grammar change).
The generator walks exported declarations after checking (so types are
resolved, generic parameters printed with `comptime`), and prints
per module: signature, `!T` error type, `using` capabilities,
`mut`/`move` parameters, and effects from
[function effects](function-effects.md). Output is CommonMark plus one static
HTML page. Code blocks in doc comments marked ` ```crank` run as tests
on all four backends under `uni.py test --doc` (Rust doctests). This
makes explicit cost (principle 5) visible in documentation: allocation and
capabilities are listed, not described in prose.

## 6. Self-hosted compiler

### Stages

| Stage | Built by | Builds | Check |
| --- | --- | --- | --- |
| S0 | Python compiler (reference) | `selfhost/*.uni` -> `crankc0` native | existing differential tests |
| S1 | `crankc0` | `selfhost/*.uni` -> `crankc1` | output of `crankc0` == Python output on the corpus |
| S2 | `crankc1` | `selfhost/*.uni` -> `crankc2` | emitted C of S1 and S2 byte-identical (fixpoint) |

The Python compiler stays the oracle until S2 is reached on the full corpus,
then becomes the bootstrap seed (Go 1.5 kept a C bootstrap step; Zig keeps a
Wasm seed `zig1.wasm`). Crank's seed is the Python compiler at a pinned
commit, so no binary is checked in. The Direct Wasm output of S2 can later
serve as a Zig-style portable seed.

### Port order and gates

1. Lexer: complete `selfhost/lexer.uni` to full parity with
   `frontend.lex` (UTF-8 via `core` [UTF-8](UTF8.md), interned
   identifiers). Gate: token stream equal on every `tests/**/*.uni`.
2. Parser: extend `selfhost/parser.uni` past the scalar subset until E900
   never fires on the corpus. Gate: AST dump equal to `Node.dump` (kind,
   token span, children) on every fixture, including diagnostics code+span for
   rejection fixtures.
3. Resolver and checker: port `modules.ModuleLoader` and
   `frontend.Checker` by pass. Gate: diagnostic code and span equal on
   every rejection fixture; accepted set equal.
4. Lowering: port `ir.Lowerer`. Gate: `ProgramIR.dump` equal.
5. C emitter (`backend.CBackend`) first, Direct Wasm second. Gate:
   emitted text equal; then S1/S2 fixpoint.

The interpreter (`runtime.py`) is not ported: it remains the
executable reference semantics for differential testing.

### Differential testing

`tests/test_selfhost_*.py` today run the Crank lexer/parser in the
interpreter and compare with `frontend`. Extend this to a harness
`selfhost_diff.py` that, per fixture and per stage, runs the Python
stage and the Crank stage (built natively) and compares the canonical dump,
plus `fuzz_differential.py` seeds as extra inputs. The self-hosted
compiler itself runs on all four backends: its own output must be identical
whether `crankc0` runs in the interpreter (small inputs), natively, or
under either Wasm backend. This is the strongest differential test the
project can have, because the compiler is the largest Crank program.

### Library prerequisites (ROADMAP phases 2-3)

File I/O, arguments and formatting through `Host` tokens and string
interning (STDLIB-DESIGN.md stage 1), hash maps (Swiss table, next actions
item 1), and `Slab`/`Id` plus `Pool`/`Handle` stores for the AST and type
graph (HANDLES-DESIGN.md section 5;
[compiler data layout](COMPILER-DATA-LAYOUT.md)). The self-host port does
not start stage 3 before these land; stages 1-2 can proceed now.

### Compile-time targets

Today a build takes ~0.6 s, dominated by clang. Python frontend time is the
rest. Targets, measured on `benchmarks/edit-reuse` and
`benchmark_scalability.py` sizes:

| Measure | Today | Target | Reference |
| --- | --- | --- | --- |
| Frontend (lex..IR), 10k lines | measured in slice 0 | <= 50 ms self-hosted | Go type-checks ~1M lines/s; Zig's self-hosted frontend targets similar |
| Check-only (`uni.py check`) | Python | <= Go's `go vet` on equal line count | |
| Debug build, small program | ~0.6 s | <= 0.15 s via Direct Wasm or clang `-O0` | Go `go build`, Zig's self-hosted x86 backend |
| Release build | ~0.6 s | no regression; clang time owned by emitted C size (next actions item 6) | Rust/Zig release builds via LLVM |

A native code generator is out of scope; for debug latency, Direct Wasm
(already emitted by Crank without clang) is the fast path, as Zig uses its
own backends for debug and LLVM for release.

## Principles check

1. **Safety by default.** No language semantics change. The self-hosted
   compiler is ordinary safe Crank: no `unsafe` outside the file I/O
   capability boundary. Package code cannot introduce `unsafe`
   silently (E805). Formatter changes cannot alter meaning: contract (c)
   checks IR equality. Conservative choice stated: packages pin exact
   revisions; no version ranges in slice 1.
2. **Proven checks cost nothing.** No check is removed by this plan. The
   self-hosted compiler must reproduce the existing proofs (call-count sums,
   fixed-array indices, Direct Wasm ranges) bit for bit; IR equality in
   stage 4 enforces that, and the SPEC arguments are unchanged.
3. **One meaning, every backend.** Tools consume the checker, not a second
   analyser (LSP, doc). Debug info: trap file:line identical across the four
   backends (test). The self-hosted compiler runs on all four backends with
   identical output.
4. **Performance, measured honestly.** Tools are off the generated-code path;
   `bench_changed.py` must show unchanged counts for builds with and
   without `--debug` and for formatted vs unformatted sources. The
   self-hosted compiler is gated by the compile-time table above against Go
   and Zig, with gaps named (clang time, Python baseline).
5. **Explicit over implicit.** The lockfile and manifest make every
   dependency and its hashes visible; no build scripts run code. Docs list
   allocation, errors and capabilities per function. The self-host's own
   allocation is through explicit arenas.
6. **Zero cost when unused.** The checker index sink, `loc` in IR and
   DWARF output are off unless requested; the CLI build path does not
   construct them. Proof: identical emitted C and Wasm bytes without the
   flags (test), identical counts (`bench_changed.py`).
7. **Established standards.** LSP 3.17, DWARF 5, WebAssembly tool-conventions
   DWARF and the Wasm `name` section, TOML 1.0, SemVer 2.0.0, CommonMark,
   SHA-256. No departures.
8. **Measure and record.** Each slice records its numbers in
   `benchmarks/<tool>/results/<commit>` with the existing receipt
   style; negative results (for example, LSP latency unacceptable without
   per-module reuse) go into ROADMAP.md.

## Gating benchmark

`benchmarks/selfhost-compile`: the self-hosted lexer+parser (and later
checker) compiling the generated 10k-line program from
`benchmark_scalability.py` plus `examples/compiler-workload`. Gate:
`bench_changed.py --max-count-increase 1` on native and Direct Wasm
executed instructions, with output checksum (token/AST dump hash) equal to
the Python oracle. The same program is a realistic workload for strings,
maps and arenas, so it also gates phase 3 library work. LSP latency is
recorded (not gated) with `profile_semantic_session.py`'s
cold/unchanged/leaf-body/public-interface scenarios driven through the LSP.

## Test plan

- LSP: protocol golden tests over stdio (initialize, didOpen with an error,
  definition across modules, hover on a generic specialisation); overlay vs
  disk content keys (`tests/test_session_*` style).
- Formatter: contracts (a)-(c) on every `tests/pass` and
  `tests/reject` fixture and `selfhost/*.uni`; a `fmt --check`
  CI step once the tree is formatted.
- Packages: E801-E805 rejection fixtures; lockfile tamper test (one byte
  changed -> E802); privacy fixtures across a package boundary.
- Debug: gdb/lldb script stops at `file.uni:N` (native); wasm-objdump
  shows `.debug_line` and `name` (both Wasm backends); trap
  location parity on four backends; byte-identical output without `--debug`.
- Docs: doctests run on four backends; exported-only listing.
- Self-host: per-stage oracle equality on the full corpus; S1/S2 fixpoint;
  self-host output identical across the four backends.

## Implementation plan (PR-sized slices)

| # | Slice | Size | Depends on |
| --- | --- | --- | --- |
| 0 | Measure Python frontend time by phase on the 10k program; record | S (~100 lines, script + receipt) | - |
| 1 | `uni.py fmt` with contracts (a)-(c), no CI enforcement | M (~500) | - |
| 2 | Format the tree; `fmt --check` in CI | S (mechanical) | 1 |
| 3 | IR `loc` field, excluded from fingerprints | S (~150) | - |
| 4 | Native/Clang Wasm `--debug`: `#line` + `-g` | S (~150) | 3 |
| 5 | Direct Wasm `name` section | S (~120) | - |
| 6 | Direct Wasm DWARF `.debug_line` | M (~400) | 3 |
| 7 | Checker index sink + `uni.py lsp` diagnostics/definition/hover | M (~600) | - |
| 8 | `uni.py doc` + doctests | M (~400) | 7 (index) |
| 9 | `crank.toml` path dependencies + E801/E803 | M (~350) | - |
| 10 | git dependencies, `crank.lock`, E802/E804/E805 | M (~500) | 9, phase 2 IO |
| 11 | Self-host lexer full parity (UTF-8, all tokens) | M (~400 Crank) | - |
| 12 | Self-host parser full grammar, AST-dump oracle, gating benchmark | L (~2000 Crank, split by grammar area) | 11 |
| 13 | `selfhost_diff.py` harness across stages and four backends | S (~250) | 11 |
| 14+ | Resolver, checker, lowering, C emitter ports; S1/S2 fixpoint | XL, one PR per pass | phases 2-3 |

Slices 1, 3, 5, 7, 9 and 11 are independent and can run in parallel
worktrees; per the ROADMAP, phase 6 proper (slice 14+) starts after
phases 3-5.

## Risks and decisions

Decided (2026-12-10), from [DESIGN-ORDER.md](DESIGN-ORDER.md) section 5:

- D6-1: whole-program semantic reuse makes LSP edits full rechecks; measure in
  slice 7, and above about 200 ms on the 10k program per-module reuse moves
  ahead of slices 8-10.
- D6-2: `#line` limits at -O3 are accepted (lines, not columns or variables
  of inlined helpers); `--debug` never changes optimisation or counts.
- D6-3: whether to refactor the Python checker's pass order for span parity is
  decided at slice 14 entry, from the first mismatch report.
- D6-4: the bootstrap seed is the Python compiler at a pinned commit, with no
  checked-in binary; slice 1 locks exact revisions only, no version ranges.
