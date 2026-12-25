# Foundation roadmap

Each stage must preserve interpreter/native/Wasm agreement, diagnostic rejection
cases, checked runtime failures, and ownership/lifetime sanitizer coverage.
The implementation history up to 2026-12-10 is in
[docs/history/roadmap-history.md](docs/history/roadmap-history.md).

## Where the language stands

The [backend and feature matrix](docs/status/production-readiness.md) compares
the features merged through [#258](https://github.com/CristianNichifor/crank-lang/pull/258)
with [#259](https://github.com/CristianNichifor/crank-lang/pull/259), merged as `af514bef`.
[#260](https://github.com/CristianNichifor/crank-lang/pull/260) added scoped teams and ordered TCP batches.
[#261](https://github.com/CristianNichifor/crank-lang/pull/261) added mixed file scheduling
and streaming peer admission. Both merged after 34 checks passed per PR.
[#262](https://github.com/CristianNichifor/crank-lang/pull/262) added Windows teams,
hosted TCP grants, record calls and checked guard normalization.
[#263](https://github.com/CristianNichifor/crank-lang/pull/263) added POSIX polling,
WASI preconnected TCP, Windows ARM64 validation and additional proof checks.
[#264](https://github.com/CristianNichifor/crank-lang/pull/264) added Windows IOCP peer scheduling,
WASI guest TCP requests and slice proof validation.
[#265](https://github.com/CristianNichifor/crank-lang/pull/265) merged the
experimental Direct Wasm compute runner and further native platform work.
[#266](https://github.com/CristianNichifor/crank-lang/pull/266) and
[#267](https://github.com/CristianNichifor/crank-lang/pull/267) merged mixed
native scheduling, worker I/O and hosted SIMD defaults. The
[original checklist](docs/status/completeness.md) records the distinction
between four-engine behavior, worker execution and platform coverage.

## Finish the language before optimization

The [general-purpose plan](docs/design/general-purpose.md) extends the
[language release plan](docs/design/full-language.md) through G0–G5.
See the [principles review](docs/design/full-language-spec.md#fit-with-the-language-principles) for syntax decisions.
The [#290 qualification record](docs/status/qualification-290.md) closes G0
and F23, the final entry on the [original checklist](docs/status/completeness.md).
Phase A compares each workload against the measured baseline. It is paused since
2026-12-24 for the [language work from real programs](#language-work-from-real-programs).
Self-hosting follows both.

| Order | Batch | Evidence required to move on |
| --- | --- | --- |
| 0 | Stabilize [#268](https://github.com/CristianNichifor/crank-lang/pull/268) | Complete. Merged as `46284ba7` after 31 PR checks and the Windows and macOS matrix passed. |
| 1 | Language and execution (B) | A reusable scoped team usable from Crank, a written Wasm execution contract and checked effects at restricted boundaries. |
| 2 | Host libraries (C) | Exercise cancellation, progress and grant isolation under backpressure. Close the named Windows and Wasm gaps in the plan. |
| 3 | Compiler and developer tools (D) | Verified documentation, checked contracts, IR diagnostics and reproducible code generation budgets. |
| 4 | Cross-platform release checks (E) | A single candidate passes the release matrix, all required examples and regression budgets. Record exclusions and close F23 with evidence. |
| 5 | General-purpose development (G1–G5) | Complete the four [integrated batches](docs/design/general-purpose.md#delivery-order) and repeat G0 qualification on the final tree. |
| 6 | Language work from real programs | Approved changes are merged with tests on all four backends, and a second real program written in Crank confirms what is still missing. |
| 7 | Dedicated optimization (A), paused | Compare every pinned workload with C on retired instructions and elapsed time. Publish Wasm and competitor results separately. |
| 8 | Incremental self-hosting (F) | Begin only after the release and performance gates pass. Keep Python as the comparison oracle during migration. |

A2 supplied vector types and four-engine tests. Further packed lowering is
performance work unless it fixes incorrect behavior. Ongoing count checks
protect existing results throughout the language batches. Batch numbers
describe dependencies, not reserved PR numbers. Proposed syntax belongs in
the [draft specification](docs/design/full-language-spec.md) until implemented.

## Nightly capabilities and limits

The [readiness checks](docs/status/production-readiness.md) distinguish
the [#271 baseline](https://github.com/CristianNichifor/crank-lang/pull/271) from follow-up work on nightly.

- [Native SIMD](docs/reference/simd-int.md) is enabled for hosted x86-64
  and AArch64 builds. Hosted core Direct Wasm uses SIMD128 for supported
  operations. Use `--scalar` for portable lowering. The
  [Wasm profiler](tools/profiling/simd_pricing_probe/pricing.md) defaults
  to `simd-v2` and retains `simd-v1` for historical comparisons.
- [Borrowed dispatch](docs/reference/borrowed-dispatch.md) supports
  `ref dyn Trait` and `mut dyn Trait` on all four backends. Both views can
  be bound to [explicitly typed locals](tests/pass/dyn-local.crk) through
  their last use. Nightly supports inherited defaults,
  [typed errors](tests/pass/dyn-fallible.crk) and [nested records](tests/pass/dyn-nested-record.crk)
  with public scalar leaves as method arguments. Methods can also return
  independent plain records. Shared methods can [lend scalar references
  and slices](tests/pass/dyn-loan.crk). Views support [shared upcasts](tests/pass/dyn-upcast.crk),
  [multiple receivers](tests/pass/dyn-multiple.crk) and
  [exclusive reborrows](tests/fixtures/dyn-mut-return.crk). The
  `--borrowed-dispatch` build option also supports nested record arguments,
  plain record results, and checked shared reference results.
- Concrete records and enums can [derive ordering](tests/pass/traits-derived-order.crk).
  Nightly extends this to [generic records](tests/pass/traits-derived-generic-order.crk)
  and generic enums with suitable field bounds and an `Equal` implementation.
  Both can derive `Equal` and `Hash`. It also adds
  [field-derived hashing](docs/reference/derived-hash.md),
  [streaming descriptions](docs/reference/derived-describe.md),
  [concrete associated types](docs/reference/iteration.md) and
  [trait bounds on records and enums](docs/reference/generic-data-contract.md).
  The [borrow checker](docs/reference/stored-views.md) can prove more slices
  disjoint using arithmetic on immutable bounds. Nightly also allows
  records to borrow from multiple disjoint mutable slice parameters.
- [Wasm workers](docs/reference/wasm-workers.md) run eligible groups with
  up to eight Node workers alongside the caller. Clang remains the default.
  Both accept granted file and stream groups, scalar floats and flat records.
  Shared cells support integers, booleans and [floating-point bit patterns](tests/pass/atomic-float.crk).
  Directory grants require a held directory on Linux or a trusted Node
  adapter on macOS and Windows. [Guest TCP requests](docs/reference/wasm-workers.md#guest-tcp-requests)
  support an exact dial or accept and ordered batches on both runners.
- Hosted Linux, macOS and Windows builds can opt into [parallel reads](docs/reference/function-effects.md)
  for eligible groups of two to eight distinct stable regular files. A separate
  [deadline option](docs/design/threads-and-task-io.md) bounds waits for
  eligible single-task reads from an exclusively held pipe. Nightly builds
  can combine the options for a [group with one deadline](tests/fixtures/task-file-deadline-group.crk).
  The deadline also applies to eligible positioned reads. A separate
  [guarded write option](docs/design/threads-and-task-io.md#guarded-writes)
  requires stable files and independent storage budgets.
  `--parallel-io` schedules 2–32 independent reads, positioned reads,
  writes and syncs together. Since #267, native `--parallel-io` also
  schedules split TCP receive and send with independent files and compute.
  On native builds, [independent socket grants](docs/reference/net.md)
  can suspend a single read or write as well as an exact transfer. The
  [macOS grant suite](https://github.com/CristianNichifor/crank-lang/actions/runs/50870688832/job/157016440630)
  passed all nine cases on Darwin at `69a976c9`.
  The compiler reports eligible spawns in `crank effects`. Arbitrary
  blocking calls still occupy a thread.
- [Scoped native teams](tools/checks/native_team/README.md) let C11 hosts on
  POSIX and Windows submit bounded batches to a Crank export, cancel
  unclaimed jobs and join in input order.
- [Bounded channels](docs/reference/sync.md) support one to eight senders
  and one to eight receivers. Messages can be integers, floats, booleans,
  a four-field `sync.Record` of those types or fixed-width blocks of one
  scalar type. Each endpoint owns a separate lease. The caller supplies capacity and storage.
  A full or empty channel returns a checked error without blocking.
- [TCP streams](tools/connected_stream/README.md) require explicit grants.
  Windows and POSIX support outbound connections, inherited connections and
  listeners. The host can shut down TCP writes after a bounded request
  while continuing to receive. `io.read_exact` reports progress on short
  input and errors. All four backends can claim a preconnected stream
  with `core:net` and an explicit `--network` grant. The [Wasm host](HOST-ABI.md#network-channel)
  uses synchronous `env` imports. WASI Preview 1 commands can
  [claim a preconnected stream or request one dial or accept](tools/wasi_socket/README.md). On POSIX and Windows [guest requests](docs/reference/net.md)
  can dial or accept once, or work through two to eight ordered grants
  with one live connection. A mismatched client ends the attempt.
  An inherited or shared listener can also serve up to eight granted
  peers with a fresh guest per connection.
  `--parallel-peers` runs them concurrently after ordered admission.
  On POSIX and Windows, `--poll-peers` multiplexes the same streams and guest pipes on one loop.
  [Streaming admission](tools/connected_stream/README.md#start-guests-as-peers-arrive)
  starts guests on arrival with 1–8 workers and up to 32 grants.
  On Linux, [file tasks on a TCP stream](tools/connected_stream/README.md#file-tasks-on-a-tcp-stream)
  use a private scratch directory per guest with `--scratch-files`.
- [Process capture](docs/reference/process.md) supports Windows and POSIX
  on native and interpreter targets. `process.run_limited` bounds retained
  output per stream. `process.run_timeout` also bounds the wait for the direct
  child. On Linux, nightly bounds temporary file contents for limits
  below the maximum `usize`. Linux `run_group_timeout` can terminate the
  original process group. Cleanup can take longer and helpers can leave the group.
  `process.Children` runs several programs at once.
- [JSON Lines](docs/reference/json-children.md#reading-json-lines-in-bounded-space)
  handles chunked input within a caller-supplied line buffer.
  [Decimal parsing](docs/reference/error-context.md) can report the byte
  that caused a failure. The [UTF-8 stream validator](docs/reference/utf8.md#validate-a-stream-and-count-scalar-values)
  handles split code points. [Ordered map removal](docs/reference/map.md#removal)
  preserves the iteration order of surviving entries.
  [Configuration errors](examples/config-location.crk) carry a line and byte column
  in caller-owned storage. [Regex replacement](docs/reference/regex.md) can
  use caller-supplied slots to bound the number of substitutions.
- [WASI filters](docs/guides/wasi-held-streams.md) transform bounded byte
  streams on both Wasm backends. The runner accepts explicit stdin and
  stdout grants or a pair of files under preopened directories.
- [Native test coverage](tests/test_native_coverage.py) reports emitted
  statement lines with `--backend native --native-coverage`. Branch coverage
  remains available through the interpreter.
- [Direct Wasm release builds](docs/guides/compiler-guide.md) can opt into
  `--reuse-direct` in a trusted, single-writer output directory. The compiler
  still checks the program before reusing matching artifacts.
- Direct Wasm emits DWARF lexical scopes for nested blocks and tracks
  changes to outer locals across those blocks. The debugger can locate
  frame-backed scalars, eligible record parameters and locals, and selected
  aliases. Nightly adds eligible tagged enums, fixed arrays and
  stable aliases of mutable slice elements.
  See [debug data](HOST-ABI.md#debug-data) for lifetime restrictions.

The
[completeness checklist](docs/status/completeness.md) tracks these gates.

## Status through #259 (2026-12-20)

The latest merged changes on `dev` include the following.

- [#242](https://github.com/CristianNichifor/crank-lang/pull/242) added
  experimental integer vectors with scalar execution, OS entropy, open-file
  kind, JSON validation and string output, byte regular expressions, numeric
  IPv4 endpoints and `crank fuzz` for generated programs.
- [#243](https://github.com/CristianNichifor/crank-lang/pull/243) added
  derived equality for records containing vectors, an opt-in Direct Wasm
  vector addition experiment, JSON traversal and decoding, and numeric IPv6
  endpoint parsing.
- [#244](https://github.com/CristianNichifor/crank-lang/pull/244) extended
  JSON number parsing and serialization, added regex alternatives and
  leftmost-longest byte offsets, and fixed process argument rollback.
- [#245](https://github.com/CristianNichifor/crank-lang/pull/245) tightened
  interpreter checks for raw pointer derivations, active loans and the
  lifetime of by-value parameters.
- [#246](https://github.com/CristianNichifor/crank-lang/pull/246) added
  internal opt-in integer SIMD lowering for Direct Wasm and native wrapping
  addition on 8-bit and 16-bit lanes.
- [#247](https://github.com/CristianNichifor/crank-lang/pull/247) added
  opt-in Direct Wasm floating-point vector lowering, module feature
  metadata and a checksum workload. Scalar builds remain the default.
  The original price proposal covered 51 instructions.
- [#248](https://github.com/CristianNichifor/crank-lang/pull/248) added
  private tests for guarded native file reads, cancellation and deadlines.
  The [Wasm worker probe](tools/checks/wasm_thread_probe/README.md) exercises
  shared memory, worker startup, refusal and cancellation.
- [#249](https://github.com/CristianNichifor/crank-lang/pull/249) tested
  positioned reads with cancellation and separate Wasm worker stacks
  during cooperative shutdown. Its private WASI input component reads
  bounded byte lists.
- [#250](https://github.com/CristianNichifor/crank-lang/pull/250) added
  typed lane masks, comparisons and selection for all ten vector shapes.
  Native integer equality and wrapping addition now have opt-in vector
  implementations across all supported widths. Scalar builds remain the
  default while target coverage and instruction prices are under review.
- [#251](https://github.com/CristianNichifor/crank-lang/pull/251) added
  wrapping integer vector subtraction and multiplication, mask operations
  and floating-point arithmetic. Native integer vector products and
  differences remain opt-in.
- [#252](https://github.com/CristianNichifor/crank-lang/pull/252) strengthened
  generic trait checks, task safety and freestanding compilation.
- [#253](https://github.com/CristianNichifor/crank-lang/pull/253) integrated
  the compute-only Wasm worker command, file stream operations, a TCP host
  with explicit grants and the borrowed dispatch compiler API.
- [#254](https://github.com/CristianNichifor/crank-lang/pull/254) added
  checked borrowed dispatch to `crank build`, native integer mask comparisons,
  bounded frame forwarding, TCP idle timeouts and explicit macOS LTO.
  See [production readiness checks](docs/status/production-readiness.md)
  for runnable checks and remaining limits.
- [#255](https://github.com/CristianNichifor/crank-lang/pull/255) added
  application workloads, improved compiler and runtime paths and fixed
  cancellation during queued builds.
- [#256](https://github.com/CristianNichifor/crank-lang/pull/256) added
  call-scoped shared trait views with multiple methods, guarded native
  file reads, two Clang Wasm compute workers, Windows process capture and
  TCP handoff, bounded WASI filters and opt-in native floating-point SIMD.
- [#257](https://github.com/CristianNichifor/crank-lang/pull/257) added
  exclusive trait parameters, scoped shared views, bounded typed channels,
  up to eight Clang Wasm workers, single-read deadlines and guest access
  to a preconnected stream on native and the interpreter.
- [#258](https://github.com/CristianNichifor/crank-lang/pull/258) merged as
  `038f953a`. It added plain record arguments and results for Clang Wasm
  workers, exact TCP transfers with partial progress, application fuzz
  replay and Direct Wasm debug locations for shared flat records.
- [#259](https://github.com/CristianNichifor/crank-lang/pull/259) merged as
  `af514bef`. It added guarded read groups, four-field record channels,
  single-use TCP requests on POSIX, process wait budgets, field-derived
  ordering and streaming JSON Lines.

## Earlier milestones through #214 (2026-12-17)

Selected changes since #183 (1c715d88, batch 9) through #214 (6b197024)
include the following.

- Batches 10-15 (#184-#192): files under WASI, debugger lines and reproducible
  builds; named allocators and checked shared storage; `ref` cells in atomic
  operations; `mut` results from `get_or_add`; batch 13 io, release stack
  reports and kv.
- Performance (#193, #194, #197, #203, #213): fewer instructions in word-count,
  group-by, kv and log-summary; a shorter map insert path; `set` and `add`
  reuse the empty slot of a missed probe; float-to-integer casts are range
  checked without calling `trunc`.
- Library (#201, #202): `core:fs` file size and resize on a file capability;
  a seedable `core:random`.
- Final names (#211, #214): `Equal`, `Ordered`, `Iterable`, `Cleanup`,
  `DirectoryAccess`, `FileAccess`, `restrict`, dotted byte builder builtins,
  traps named by words, new trap codes for invalid shifts and exhausted identity
  tokens. No aliases; rename scripts are in `tools/rename/`.
- Tests (#200): the ThreadSanitizer control is deterministic.
- Docs and plans (#189, #195, #198, #204, #210, #212): F12 met and F22 dropped,
  an agent quick reference, phases A to F, the final syntax proposal, accepted
  lines cleared and the valid-text design parked, self-hosting gated on
  threads, SIMD and three platforms.

What is left before self-hosting: [docs/status/completeness.md](docs/status/completeness.md)
and the phases below.

## Language work from real programs

Owner decision, 2026-12-24: speed work is paused, and approved language features
come before self-hosting. This replaces the rule to keep the language surface
steady until after bootstrapping.

Programs written in Crank show what to change. The first is a source
formatter, the second a small build tool. Each records what the language, the
library and the tools lacked, ranked by how much it hurt.

1. Accept safe programs that the ownership rules refuse, without new syntax.
2. One mistake gives one error, and faster answers in the editor and in `crank check --watch`.
3. [Errors that carry data](docs/design/error-data-design.md), up to 8 bytes first.
4. [Several child processes at once](docs/design/parallel-processes-design.md), which the build tool needs for `--jobs`.

[Enum variants with a text](docs/design/enum-text-design.md) are parked: the second program had one small table for them.

New syntax needs a design and the owner's approval. Every change keeps the standing
rule below: tests on all four backends and no cost when unused.

## Performance

Phase A is paused. The correctness and performance gates still apply to every
change, and no budget is raised. When it resumes, use the same workloads to
judge the self-hosted compiler later.

### Application performance

Keep the [per-workload target](docs/status/completeness.md) of at most
1.0× C for both instructions and wall time. Aim to beat the fastest comparable
implementation on each real workload. Report C, Rust, Go and Zig separately
where equivalent programs exist. A missing port is an unmeasured comparison.
Include application workloads such as log processing and configuration validation
alongside kernels. Compare Direct Wasm with Clang Wasm separately.

For each comparison, verify the same input, work and output. Record revisions,
host, compiler flags, thread count, cache state and input size. Alternate run
order, retain raw samples and publish paired ratios and uncertainty. Call a
timing win only when the interval is below 1.0 and it repeats on a quiet host.
Show losses alongside wins. Report peak RSS, binary size and build time
separately. For parallel workloads include single-thread performance, scaling
and tail latency where relevant. Keep safety checks and resource limits intact.

The [#290 competitor baseline](https://github.com/CristianNichifor/crank-lang/actions/runs/51210019666)
shows where to start. On large inputs native N-body and sort each took
1.04× C time. Direct Wasm expressions took 1.17× Clang Wasm time and group-by
took 1.11×. These shared-runner timings guide profiling.

### Large builds before self-hosting

Optimize single-threaded compilation first. The targets below apply to the
self-hosted compiler. The 1–3 million lines/s goal applies to parallel
compilation of one project. Judge the Python compiler by the latency of
checks and edits instead, and keep recording its lines/s as the baseline.
A private edit in a compiler session should take at most 200 ms.

| Compiler workers | Target physical source lines/s |
| ---: | ---: |
| 1 | 200,000–300,000 |
| 4 | 500,000–900,000 |
| 8 | ≥1,000,000 |
| 16–32 | 2,000,000–3,000,000+ |

Report speedup against one worker on the same host and input. Keep concurrent
independent builds separate. The primary comparison is a fresh
compilation through checked C emission, including ownership checks and
lowering. Also publish full clean-build throughput from process launch
through native linking, with the build mode named.

Count actual physical source lines in each distinct input file once.
Publish bytes, tokens, module count, hardware, parallelism and cache state
with elapsed times. Use real projects alongside generated scaling inputs.
Report lexer throughput separately. For incremental edits report latency,
changed lines and reuse counts. Never credit unchanged files as newly
compiled lines.

Measure the Python compiler on real projects and the generated 10k and 50k
workloads. Record actual lines, modules, throughput, peak RSS and retained
memory across edits. Separate startup, parsing, checking, specialization,
emission, external compilation and benchmark verification. Compare clean
builds, unchanged builds and leaf edits against fresh compilation. Check
canonical IR, emitted output and diagnostics for agreement. Include changes
to shared interfaces when testing invalidation.

The [10k CI baseline](https://github.com/CristianNichifor/crank-lang/actions/runs/51211057632)
measured the frontend through C emission. Session time relative to fresh was
1.245× cold, 0.606× unchanged and 0.625× after a leaf edit. Reduce the cold
penalty and memory cost while preserving edit speed. The
[50k Linux run](https://github.com/CristianNichifor/crank-lang/actions/runs/51246897490)
completed three verified rounds within 300 seconds. One compiler worker
processed 49,808 physical lines in a median 10.651 seconds through fresh
C emission (4,676 lines/s), excluding process startup and native linking.

Carry these measurements into Phase F. Compare successive compiler generations
on the same sources and hardware. Measure the effect of self-hosting directly.

Also, measured first: `sum` and `dot` for float slices in a fixed pairwise
order ([numerics F2a](docs/design/numerics-design.md)).

Also in phase A, on one condition:

- `restrict` on `mut` slices, when a benchmark loses to C and the cause is that
  Clang cannot rule out overlap. Measured gain: at most 0.03% of the instructions
  on eight programs, each built as one C unit
  ([review, E3](docs/design/ideas-review-2026-12.md#experiments)). Risk: a silent
  wrong result where C callers pass slices that overlap, or where a reference
  leads to atomic cells. Scalar `mut` parameters have it already (SPEC.md,
  "Mutable parameter exclusivity").

## Phases ahead

The phase map below preserves the original areas of work. Use the
[delivery plan](docs/design/full-language.md) for the finite release criteria.

What "complete" means before phase F starts, as a checklist with lanes and
showcase programs: [docs/status/completeness.md](docs/status/completeness.md).

Standing rule for every phase: each new feature ships with a benchmark
program under the count gate and differential tests on all four backends
(interpreter, native, Clang Wasm, Direct Wasm), and costs nothing when
unused.

Historical: the numbered phases 2 to 6 are replaced by the phases below. Phase 2
(runtime and resource profiles) is met, see [resource profiles](docs/reference/resource-profiles.md),
[bounded memory](docs/reference/bounded-memory.md) and [host ABI](HOST-ABI.md);
phases 3 to 5 became C, B and D, and phase 6 became F.

| Phase | Scope |
| --- | --- |
| A2. SIMD | Explicit vector types, tested on all four backends, available before the dedicated speed work. [First-slice proposal](docs/design/simd-first-slice.md) covers the initial type, operations, backend representation and the original Direct Wasm and count-gate questions |
| B. Language core depth | generics and traits (`derive`, `dyn`); pattern matching limits only if the owner reopens them; `unsafe` aliasing and provenance rules; parallel tasks on Wasm; threads beyond `task.parallel`, with a written decision and plan for Wasm threads; file and network I/O inside tasks |
| C. Library breadth | process, net, random, JSON and regex modules; fs truncate, locks and metadata; small helpers |
| D. Interop and tooling | WASI 0.2, lockfile, debugger variables and Direct Wasm DWARF, `crank fuzz`, ctypes generator, PGO measurement |
| E. Portability | Linux, macOS and Windows, built and tested in CI on the free GitHub-hosted runners (`macos-latest`, `windows-latest`); then cross targets |
| A. Performance | 1.0x C on every workload, instructions and wall time (see the [current baseline](#performance)); win back perf-debt rows; Direct Wasm against Clang Wasm lane; competitor run; SIMD measurement |
| F. Self-hosting | starts after phase A and only after concurrency, threads, SIMD and the three platforms are done and tested on all four backends (owner, 2026-12-17), and only once we are confident it benefits the language: adding features is easier in the Python compiler now; the switch is incremental; CrankOS after (kernel step K5, [kernel suitability](docs/status/kernel-suitability.md)) |

Owner-approved order (revised 2026-12-24): A2, B, C, D, E, G0–G5, language work from real programs, A, F.
The [#290 qualification](docs/status/qualification-290.md) opened Phase A, which is now paused. The standing performance and correctness gates apply throughout.
Starting points for F: [lexer](docs/internals/selfhost-lexer.md),
[parser](docs/internals/selfhost-parser.md).

Layering rule (owner, binding): `base:` = freestanding runtime (no OS);
`core:` = stdlib on base (text, bytes, collections, io, fs, process...);
`vendor:` = audited, content-pinned C/Wasm FFI wrappers, defined but no
bindings until needed. File = module, private by default, `pub` to export,
qualified imports and calls only (no `value.method()`), explicit allocators
and capability tokens (no ambient authority). Every new module lands in its
layer.
