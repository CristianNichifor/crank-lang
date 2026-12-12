# Foundation roadmap

Each stage must preserve interpreter/native/Wasm agreement, diagnostic rejection
cases, checked runtime failures, and ownership/lifetime sanitizer coverage.
The implementation history up to 2026-12-10 is in
[docs/history/roadmap-history.md](docs/history/roadmap-history.md).

## Status (2026-12-11)

Merged into `dev` today:

- #121, #122: trains A and B. Closures and escaping `own fn`, shortest-float
  printing, ThinLTO by default, parallel task cutoff; unsafe and `base:c`
  pointers, kernel builds, `base:atomic`, bounds facts, generic and `mut`
  iteration.
- #125: direct copies into destinations, cheaper `try`.
- #126: train C. `IO` is bound from `Host` with `stdio(host)` and the
  `IO {}` literal is E141; `task.request_cancel`, `time.Clock` and live task
  deadlines; codepoint step on Wasm and native; `Host` in the prelude.
- #127: faster map lookups and word-at-a-time ASCII validation.
- #128: `core.sort`, and sort, nbody and packets workloads.
- #129: stored and fallible borrowed views.
- #130: `str` bytes as a read-only `[]u8` view, `bytes(s)` in `core.text`,
  test blocks in every pass fixture.
- #132: benchmark programs bind `IO` from the host; `tools/bench/bench_changed.py` skips
  a workload the base cannot build.

Merged later: #133 binds read-only
buffer loops over plain records in place. Open: #131 (draft) stores map keys in one buffer; with #133 its borrowing row is still +3.0% on Direct Wasm (gate 1%).

## Competitor results, 2026-12-11 run

CI run 48815845550; the coordinator fills in the table at the marker.

Competitor CI run 48815845550 on `dev` at 26269ac (shared GitHub runner, AMD EPYC 7763, 5 rounds, medians). Large inputs, native process wall time relative to C (lower is better). This is one noisy run, so read it as direction only.

| Program | Crank native vs C | 2026-12-10 | Direct Wasm vs Clang Wasm (guest ms) |
| --- | ---: | ---: | ---: |
| packets | 0.84x (7.60 / 9.00 ms) | 1.15x | 0.90x |
| config-arena | 0.99x (4.07 / 4.10 ms) | 1.05x | 0.83x (fourth call) |
| binary-trees | 1.01x (124 / 123 ms) | 1.23x | 1.21x |
| nbody | 1.04x (12.02 / 11.58 ms) | 0.93x | 0.50x |
| expressions | 1.05x (3.88 / 3.69 ms) | 1.11x | 0.98x |
| sort | 1.39x (61.99 / 44.60 ms) | new | 1.34x |
| group-by | 1.43x (120 / 83.94 ms) | new | 1.07x |
| word-count | 1.45x (66.61 / 46.05 ms) | 1.59x | 1.08x |
| json | 1.90x (38.55 / 20.27 ms) | new | 0.97x |

The largest gaps are now the map- and byte-heavy programs: json, word-count, group-by and sort. On word-count, the key buffer (#131, 0.971x C by instructions, measured locally) is the pending fix. Build time is about 1.0 s per native program, against 0.09-0.15 s for C.

## Competitor results, 2026-12-10 run

The table below is the 2026-12-10 run, unchanged.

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

## Next actions: performance close-out

State on `dev` at 26269ac. Nothing below is measured as done unless a
number says so.

1. **Map.** #127 is merged (faster lookups, rehash moves only relocating
   entries, load 4). The shared key buffer is PR #131 (draft): it needs
   `get_key_ref` to return `![]u8` (#129, merged) and, for the borrowing
   workload, the in-place buffer loops of #133 (merged). Its own gate run
   reached word-count medium 0.971 against C instructions, short of the 0.95
   target, and failed on compile wall time only. Seeded hash and a
   Swiss-table map are still branches (`perf/seeded-hash-2`,
   `perf/swiss-map-3`), not merged.
2. `mut` exclusivity: emit `restrict` or copy to locals where exclusivity
   is proven. Scalar `mut` parameters are already `restrict` in emitted C
   (SPEC.md, Mutable parameter exclusivity); the rest is open.
3. nbody at `-O3` (91.6M vs 70.8M instructions on 2026-12-10). Native
   release builds now compile at `-O3` (`crank_lang/backends/c/backend.py:2659`) and #128 added
   float facts and a `sqrt` domain check; the instruction count has not been
   re-measured here.
4. Direct Wasm config-arena (~1.3x warm by instructions); not re-measured.
5. binary-trees: the last gap needs a language feature (checked handles or
   arena pointers).
6. Build time: emitted C size and include-scan overlap.
7. Fused try `buffer_push`: still waits on a timing decision. #125 landed
   always-inline small fallible leaves and status-only results.

## Phases ahead

What "complete" means before phase 6 starts, as a checklist with lanes and
showcase programs: [docs/status/completeness.md](docs/status/completeness.md).

Standing rule for every phase: each new feature ships with a benchmark
program under the count gate and differential tests on all four backends
(interpreter, native, Clang Wasm, Direct Wasm), and costs nothing when
unused.

| Phase | Scope | Entry | Exit |
| --- | --- | --- | --- |
| 2. Runtime and resource profiles | Allocators, bounded memory, host capabilities | Performance close-out done (map key buffer, #131, is open) | Allocator and memory bounds selectable per profile; `IO {}` becomes a real capability: #126 binds it from `Host` with `stdio(host)` and makes the literal E141, while its fields are still erased at run time; `core.fs` `File` tokens carry real host handles with streaming `read`/`write` on all four backends ([resource profiles](docs/reference/resource-profiles.md), [bounded memory](docs/reference/bounded-memory.md), [host ABI](HOST-ABI.md)) |
| 3. Library foundations for self-hosting | Strings and interning, file I/O, collections, compiler data | Phase 2 capabilities for file I/O | Library covers what the compiler needs ([compiler data layout](docs/internals/compiler-data-layout.md)) |
| 4. Concurrency | Async, cancellation, structured concurrency | Phase 2 host capabilities | Structured tasks with cancellation on all four backends |
| 5. Interop | WASI, Component Model | Phase 2 capabilities; phase 4 for async interfaces | Programs run under a WASI host and as components (today: env host contract only) |
| 6. Self-hosting the compiler | Port the compiler to Crank | Phases 3-5 | The Crank compiler builds itself with matching output (starting points: [lexer](docs/internals/selfhost-lexer.md), [parser](docs/internals/selfhost-parser.md)) |
