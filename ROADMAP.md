# Foundation roadmap

Each stage must preserve interpreter/native/Wasm agreement, diagnostic rejection
cases, checked runtime failures, and ownership/lifetime sanitizer coverage.
The implementation history up to 2026-12-10 is in
[docs/history/roadmap-history.md](docs/history/roadmap-history.md).

## Status (2026-12-14)

`dev` is at #183 (1c715d88, batch 9).

- #143-#153: typed errors, distinct types, labels, inference, real file handles,
  `Cleanup` and `MustConsume`, the format writer, the `bounded` profile.
- #155-#172: a diagnostic registry test, paths and directories, trap reports,
  `catch |e|`, error `include`, `Option`, named-field variants, the test runner,
  typed file errors, the log summariser.
- #173-#178: short forms, typed library errors, leak checks, a compiler speed
  gate, the config checker, `i8`/`i16`/`u16`, permissions per library.
- Batch 5 (#179): views inside values and constant tables.
- #180: C exports with slices, records and errors, every C number type in
  imports, `--emit c`, static libraries, one spelling per form.
- #181: a dense `core:map`, trap reports and a trap hook for C hosts.
- #182: no text errors; every builtin that can fail names its error enum.
- #183: an edit recompiles only the C of the modules it changes.

What is left before self-hosting: [docs/status/completeness.md](docs/status/completeness.md).

## Performance

The bar, all numbers and their runs are in section 5 of
[docs/status/completeness.md](docs/status/completeness.md). Competitor run
49266380539 (`dev` at c2b6b394, 2026-12-14, one noisy shared runner, 5 rounds,
config-arena 3):

- Native against C on large input: 0.91x to 1.25x on eight of nine workloads.
  Above the 1.25x bar: json 1.29x. At it: sort 1.25x and word-count 1.24x.
- Direct Wasm against Clang Wasm on large input: 0.75x (nbody) to 1.40x (group-by).
- Build: 0.96-1.15 s for a native release build, 0.08-0.34 s for C.

Next, in this order:

1. json: a wall-time profile.
2. word-count: a wall-time profile on large input.
3. sort and group-by: profile and fix.
4. binary-trees: needs a language feature (checked handles or arena pointers).
5. Build time: smaller emitted C and fewer repeated scans.

Also, measured first: `sum` and `dot` for float slices in a fixed pairwise
order ([numerics F2a](docs/design/numerics-design.md)).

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
| 2. Runtime and resource profiles | Allocators, bounded memory, host capabilities | Met, except the map key buffer (#131, closed unmerged) | Allocator and memory bounds selectable per profile; `IO {}` becomes a real capability: #126 binds it from `Host` with `stdio(host)` and makes the literal E141, and its two streams are real handles that `context_of` can redirect; `core.fs` `File` tokens carry real host handles with streaming `read`/`write` on all four backends ([resource profiles](docs/reference/resource-profiles.md), [bounded memory](docs/reference/bounded-memory.md), [host ABI](HOST-ABI.md)) |
| 3. Library foundations for self-hosting | Strings and interning, file I/O, collections, compiler data | Phase 2 capabilities for file I/O | Library covers what the compiler needs ([compiler data layout](docs/internals/compiler-data-layout.md)) |
| 4. Concurrency | Async, cancellation, structured concurrency | Phase 2 host capabilities | Structured tasks with cancellation on all four backends |
| 5. Interop | WASI, Component Model | Phase 2 capabilities; phase 4 for async interfaces | Programs run under a WASI host and as components (today: env host contract only) |
| 6. Self-hosting the compiler | Port the compiler to Crank | Phases 3-5 | The Crank compiler builds itself with matching output (starting points: [lexer](docs/internals/selfhost-lexer.md), [parser](docs/internals/selfhost-parser.md)) |

| Phase | Scope |
| --- | --- |
| A. Performance | 1.0x C on every workload, instructions and wall time (native instructions today: kv 1.068x, word-count 1.042x, log-summary 1.019x, group-by 0.94x, json 0.98x); win back perf-debt rows; Direct Wasm against Clang Wasm lane; competitor run; SIMD measurement |
| A2. SIMD | Explicit vector types, placed right after A, so the speed work shows what vectors gain; tested on all four backends (Wasm vectors need a decision on the Direct Wasm side) |
| B. Language core depth | generics and traits (`derive`, `dyn`); pattern matching limits only if the owner reopens them; `unsafe` aliasing and provenance rules; parallel tasks on Wasm; threads beyond `task.parallel`, with a written decision and plan for Wasm threads; file and network I/O inside tasks |
| C. Library breadth | process, net, random, JSON and regex modules; fs truncate, locks and metadata; small helpers |
| D. Interop and tooling | WASI 0.2, lockfile, debugger variables and Direct Wasm DWARF, `crank fuzz`, ctypes generator, PGO measurement |
| E. Portability | Linux, macOS and Windows, built and tested in CI on the free GitHub-hosted runners (`macos-latest`, `windows-latest`); then cross targets |
| F. Self-hosting | starts only after concurrency, threads, SIMD and the three platforms are done and tested on all four backends (owner, 2026-12-17), and only once we are confident it benefits the language: adding features is easier in the Python compiler now; the switch is incremental; CrankOS after (kernel step K5, [kernel suitability](docs/status/kernel-suitability.md)) |

A runs in parallel with B and C. These phases (owner-approved 2026-12-17)
replace the order of phases 3-6 above: phase F is phase 6.

Layering rule (owner, binding): `base:` = freestanding runtime (no OS);
`core:` = stdlib on base (text, bytes, collections, io, fs, process...);
`vendor:` = audited, content-pinned C/Wasm FFI wrappers, defined but no
bindings until needed. File = module, private by default, `pub` to export,
qualified imports and calls only (no `value.method()`), explicit allocators
and capability tokens (no ambient authority). Every new module lands in its
layer.
