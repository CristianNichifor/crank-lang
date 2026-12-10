# Foundation roadmap

Each stage must preserve interpreter/native/Wasm agreement, diagnostic rejection
cases, checked runtime failures, and ownership/lifetime sanitizer coverage.
The implementation history up to 2026-12-10 is in
[docs/ROADMAP-HISTORY.md](docs/ROADMAP-HISTORY.md).

## Status (2026-12-10)

Competitor CI run on `dev` after #71, large inputs, native wall time
relative to C (lower is better):

| Program | Crank native vs C | Note | Direct Wasm vs Clang Wasm |
| --- | ---: | --- | --- |
| nbody | 0.93x | | faster |
| config-arena | 1.05x | | ~1.3x warm, by instructions |
| expressions | 1.11x | instructions within 0.2% of C after #74's stdin fix | ~2.6% over by instructions, with pending work |
| packets | 1.15x | 0.97x by instructions | faster |
| binary-trees | 1.23x | | 1.15-1.2x |
| word-count | 1.59x | | ~1.35x |

Rust, Go and Zig run in the same competitor job; this table tracks the C
baseline only.

- Builds take about 0.6 s, mostly in clang.
- Comparisons are moving to release defaults: C `-O3`, Rust
  `opt-level=3`, Zig `ReleaseSafe` (as the harness builds it). At `-O3`,
  nbody executes 91.6M instructions against 70.8M for C; this is under
  investigation.

## Decisions (2026-12-10)

- **Stack protector stays on** in native builds.
- **Count gate** weighs copy bytes and expensive Wasm instructions
  (i64 div/rem 20, i32 12, f64 div/sqrt 8, f32 6, `call_indirect` 4,
  `memory.grow` 100).
- **Discovery reuse:** a verified `SemanticSession` hit reuses discovery.
- **Native release** builds at `-O3` (pending merge); `--target-cpu` is
  opt-in only.
- **Additions bounded by call count** are accepted on all four backends
  ([SPEC.md, Additions bounded by call count](SPEC.md#additions-bounded-by-call-count)).
- **Fused try `buffer_push`** is pending a timing decision.

## Next actions: performance close-out

1. Seeded hash and a Swiss-table map.
2. `mut` exclusivity: emit `restrict` or copy to locals where exclusivity
   is proven.
3. nbody at `-O3` (91.6M vs 70.8M instructions).
4. Direct Wasm config-arena (~1.3x warm by instructions).
5. binary-trees: the last gap needs a language feature (checked handles or
   arena pointers).
6. Build time: emitted C size and include-scan overlap.

## Phases ahead

Standing rule for every phase: each new feature ships with a benchmark
program under the count gate and differential tests on all four backends
(interpreter, native, Clang Wasm, Direct Wasm), and costs nothing when
unused.

| Phase | Scope | Entry | Exit |
| --- | --- | --- | --- |
| 2. Runtime and resource profiles | Allocators, bounded memory, host capabilities | Performance close-out done | Allocator and memory bounds selectable per profile; `IO {}` (today an empty marker) becomes a real capability ([resource profiles](docs/RESOURCE-PROFILES.md), [bounded memory](docs/BOUNDED-MEMORY.md), [host ABI](HOST-ABI.md)) |
| 3. Library foundations for self-hosting | Strings and interning, file I/O, collections, compiler data | Phase 2 capabilities for file I/O | Library covers what the compiler needs ([compiler data layout](docs/COMPILER-DATA-LAYOUT.md)) |
| 4. Concurrency | Async, cancellation, structured concurrency | Phase 2 host capabilities | Structured tasks with cancellation on all four backends |
| 5. Interop | WASI, Component Model | Phase 2 capabilities; phase 4 for async interfaces | Programs run under a WASI host and as components (today: env host contract only) |
| 6. Self-hosting the compiler | Port the compiler to Crank | Phases 3-5 | The Crank compiler builds itself with matching output (starting points: [lexer](docs/SELFHOST-LEXER.md), [parser](docs/SELFHOST-PARSER.md); slices and build-time exits: [fast compiler](docs/FAST-COMPILER.md)) |
