# Foundation roadmap

Each stage must preserve interpreter/native/Wasm agreement, diagnostic rejection
cases, checked runtime failures, and ownership/lifetime sanitizer coverage.
The implementation history up to 2026-12-10 is in
[docs/history/roadmap-history.md](docs/history/roadmap-history.md).

## Status (2026-12-13)

`dev` is at #179 (35035ca7, batch 5); batch 6 is a branch.

- #143-#153: typed errors, distinct types, labels, inference, real file handles,
  `Drop` and `MustConsume`, the format writer, the `bounded` profile.
- #155-#172: a diagnostic registry test, paths and directories, trap reports,
  `catch |e|`, error `include`, `Option`, named-field variants, the test runner,
  typed file errors, the log summariser.
- #173-#178: short forms, typed library errors, leak checks, a compiler speed
  gate, the config checker, `i8`/`i16`/`u16`, permissions per library.
- Batch 5 (#179): views inside values and constant tables.
- Batch 6 (branch): more C types, `--emit c`, length facts.

What is left before self-hosting: [docs/status/completeness.md](docs/status/completeness.md).

## Performance

The bar, all numbers and their runs are in section 5 of
[docs/status/completeness.md](docs/status/completeness.md). Competitor run
49104860090 (`dev` at 35035ca7, 2026-12-13, one noisy shared runner, 5 rounds,
config-arena 3):

- Native against C on large input: 0.97x to 1.20x on seven of nine workloads.
  Above the 1.25x bar: word-count 1.33x and json 1.26x.
- Direct Wasm against Clang Wasm on large input: 0.74x (nbody) to 1.36x (sort).
- Build: 0.75-0.94 s for a native release build, 0.06-0.29 s for C.

word-count on large input needs 0.78x the instructions of C but 1.33x its time,
so instructions alone do not decide there.

Next, in this order:

1. word-count: a wall-time profile on large input, then the map (D1).
2. json: a wall-time profile.
3. sort and group-by: profile and fix.
4. binary-trees: needs a language feature (checked handles or arena pointers).
5. Build time: smaller emitted C and fewer repeated scans.

Later, on one condition:

- `restrict` on `mut` slices, when a benchmark loses to C and the cause is that
  Clang cannot rule out overlap. Measured gain: at most 0.03% of the instructions
  on eight programs, each built as one C unit
  ([review, E3](docs/design/ideas-review-2026-12.md#experiments)). Risk: a silent
  wrong result where C callers pass slices that overlap, or where a reference
  leads to atomic cells. Scalar `mut` parameters have it already (SPEC.md,
  "Mutable parameter exclusivity").

## Phases ahead

What "complete" means before phase 6 starts, as a checklist with lanes and
showcase programs: [docs/status/completeness.md](docs/status/completeness.md).

Standing rule for every phase: each new feature ships with a benchmark
program under the count gate and differential tests on all four backends
(interpreter, native, Clang Wasm, Direct Wasm), and costs nothing when
unused.

| Phase | Scope | Entry | Exit |
| --- | --- | --- | --- |
| 2. Runtime and resource profiles | Allocators, bounded memory, host capabilities | Met, except the map key buffer (#131, closed unmerged) | Allocator and memory bounds selectable per profile; `IO {}` becomes a real capability: #126 binds it from `Host` with `stdio(host)` and makes the literal E141, while its fields are still erased at run time; `core.fs` `File` tokens carry real host handles with streaming `read`/`write` on all four backends ([resource profiles](docs/reference/resource-profiles.md), [bounded memory](docs/reference/bounded-memory.md), [host ABI](HOST-ABI.md)) |
| 3. Library foundations for self-hosting | Strings and interning, file I/O, collections, compiler data | Phase 2 capabilities for file I/O | Library covers what the compiler needs ([compiler data layout](docs/internals/compiler-data-layout.md)) |
| 4. Concurrency | Async, cancellation, structured concurrency | Phase 2 host capabilities | Structured tasks with cancellation on all four backends |
| 5. Interop | WASI, Component Model | Phase 2 capabilities; phase 4 for async interfaces | Programs run under a WASI host and as components (today: env host contract only) |
| 6. Self-hosting the compiler | Port the compiler to Crank | Phases 3-5 | The Crank compiler builds itself with matching output (starting points: [lexer](docs/internals/selfhost-lexer.md), [parser](docs/internals/selfhost-parser.md)) |
