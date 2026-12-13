# Foundation roadmap

Each stage must preserve interpreter/native/Wasm agreement, diagnostic rejection
cases, checked runtime failures, and ownership/lifetime sanitizer coverage.
The implementation history up to 2026-12-10 is in
[docs/history/roadmap-history.md](docs/history/roadmap-history.md).

## Status (2026-12-13)

`dev` is at #178 (db8c0ec9). Batch 5 (#179) is open; batch 6 is a branch.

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

The bar, the newest numbers and their runs are in section 5 of
[docs/status/completeness.md](docs/status/completeness.md). The newest
competitor run on `dev` is 48815845550 (26269ac, 2026-12-11); nothing newer has
wall times. By instructions (cachegrind run 49101125713, #179 at 541c3391) Crank
is at 0.891x C on packets, 0.924x on nbody, 0.976x on expressions, 1.081x on
word-count and 1.150x on binary-trees.

Next, in this order:

1. A new competitor run on `dev`.
2. Map: the shared key buffer (#131, open), for word-count and group-by.
3. sort and group-by: profile and fix.
4. json: a wall-time profile.
5. binary-trees: needs a language feature (checked handles or arena pointers).
6. `mut` exclusivity: emit `restrict` or copy to locals where it is proven.
   Scalar `mut` parameters are done (SPEC.md, "Mutable parameter exclusivity").
7. Build time: smaller emitted C and fewer repeated scans.

## Phases ahead

What "complete" means before phase 6 starts, as a checklist with lanes and
showcase programs: [docs/status/completeness.md](docs/status/completeness.md).

Standing rule for every phase: each new feature ships with a benchmark
program under the count gate and differential tests on all four backends
(interpreter, native, Clang Wasm, Direct Wasm), and costs nothing when
unused.

| Phase | Scope | Entry | Exit |
| --- | --- | --- | --- |
| 2. Runtime and resource profiles | Allocators, bounded memory, host capabilities | Met, except the map key buffer (#131, open) | Allocator and memory bounds selectable per profile; `IO {}` becomes a real capability: #126 binds it from `Host` with `stdio(host)` and makes the literal E141, while its fields are still erased at run time; `core.fs` `File` tokens carry real host handles with streaming `read`/`write` on all four backends ([resource profiles](docs/reference/resource-profiles.md), [bounded memory](docs/reference/bounded-memory.md), [host ABI](HOST-ABI.md)) |
| 3. Library foundations for self-hosting | Strings and interning, file I/O, collections, compiler data | Phase 2 capabilities for file I/O | Library covers what the compiler needs ([compiler data layout](docs/internals/compiler-data-layout.md)) |
| 4. Concurrency | Async, cancellation, structured concurrency | Phase 2 host capabilities | Structured tasks with cancellation on all four backends |
| 5. Interop | WASI, Component Model | Phase 2 capabilities; phase 4 for async interfaces | Programs run under a WASI host and as components (today: env host contract only) |
| 6. Self-hosting the compiler | Port the compiler to Crank | Phases 3-5 | The Crank compiler builds itself with matching output (starting points: [lexer](docs/internals/selfhost-lexer.md), [parser](docs/internals/selfhost-parser.md)) |
