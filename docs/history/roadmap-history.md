# Roadmap history

Implementation history moved verbatim from [ROADMAP.md](../../ROADMAP.md) on
2026-12-10 and 2026-12-25 (relative links adjusted for this folder).

## State as of #267 (2026-12-21)

The [backend and feature matrix](../status/production-readiness.md) compares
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
[original checklist](../status/completeness.md) records the distinction
between four-engine behavior, worker execution and platform coverage.

## Order of the batches up to #290 (2026-12-23)

The [general-purpose plan](../design/general-purpose.md) extends the
[language release plan](../design/full-language.md) through G0–G5.
See the [principles review](../design/full-language-spec.md#fit-with-the-language-principles) for syntax decisions.
The [#290 qualification record](../status/qualification-290.md) closes G0
and F23, the final entry on the [original checklist](../status/completeness.md).
Phase A compares each workload against the measured baseline. It is paused since
2026-12-24 for the [language work from real programs](../../ROADMAP.md#language-work-from-real-programs).
Self-hosting follows both.

| Order | Batch | Evidence required to move on |
| --- | --- | --- |
| 0 | Stabilize [#268](https://github.com/CristianNichifor/crank-lang/pull/268) | Complete. Merged as `46284ba7` after 31 PR checks and the Windows and macOS matrix passed. |
| 1 | Language and execution (B) | A reusable scoped team usable from Crank, a written Wasm execution contract and checked effects at restricted boundaries. |
| 2 | Host libraries (C) | Exercise cancellation, progress and grant isolation under backpressure. Close the named Windows and Wasm gaps in the plan. |
| 3 | Compiler and developer tools (D) | Verified documentation, checked contracts, IR diagnostics and reproducible code generation budgets. |
| 4 | Cross-platform release checks (E) | A single candidate passes the release matrix, all required examples and regression budgets. Record exclusions and close F23 with evidence. |
| 5 | General-purpose development (G1–G5) | Complete the four [integrated batches](../design/general-purpose.md#delivery-order) and repeat G0 qualification on the final tree. |
| 6 | Language work from real programs | Approved changes are merged with tests on all four backends, and a second real program written in Crank confirms what is still missing. |
| 7 | Dedicated optimization (A), paused | Compare every pinned workload with C on retired instructions and elapsed time. Publish Wasm and competitor results separately. |
| 8 | Incremental self-hosting (F) | Begin only after the release and performance gates pass. Keep Python as the comparison oracle during migration. |

A2 supplied vector types and four-engine tests. Further packed lowering is
performance work unless it fixes incorrect behavior. Ongoing count checks
protect existing results throughout the language batches. Batch numbers
describe dependencies, not reserved PR numbers. Proposed syntax belongs in
the [draft specification](../design/full-language-spec.md) until implemented.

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
  The [Wasm worker probe](../../tools/checks/wasm_thread_probe/README.md) exercises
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
  See [production readiness checks](../status/production-readiness.md)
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

What is left before self-hosting: [docs/status/completeness.md](../status/completeness.md)
and the phases below.

## Old phase numbers

The numbered phases 2 to 6 were replaced by the phases A to F of the
[roadmap](../../ROADMAP.md#phases-ahead). Phase 2 (runtime and resource profiles) is met,
see [resource profiles](../reference/resource-profiles.md),
[bounded memory](../reference/bounded-memory.md) and [host ABI](../../HOST-ABI.md);
phases 3 to 5 became C, B and D, and phase 6 became F.

## Language work before self-hosting (2026-12-24)

Owner decision: speed work is paused, and approved language features come before
self-hosting. This replaced the rule to keep the language surface steady until after
bootstrapping. The pause ended on 2026-12-25.

## Status and decisions (2026-12-10)

Moved from [ROADMAP.md](../../ROADMAP.md) on 2026-12-11. The competitor table of
that run stays in ROADMAP.md.

- Builds take about 0.6 s, mostly in clang.
- Comparisons are moving to release defaults: C `-O3`, Rust
  `opt-level=3`, Zig `ReleaseSafe` (as the harness builds it). At `-O3`,
  nbody executes 91.6M instructions against 70.8M for C; this is under
  investigation.

### Decisions (2026-12-10)

- **Stack protector stays on** in native builds.
- **Count gate** weighs copy bytes and expensive Wasm instructions
  (i64 div/rem 20, i32 12, f64 div/sqrt 8, f32 6, `call_indirect` 4,
  `memory.grow` 100).
- **Discovery reuse:** a verified `SemanticSession` hit reuses discovery.
- **Native release** builds at `-O3` (pending merge); `--target-cpu` is
  opt-in only.
- **Additions bounded by call count** are accepted on all four backends
  ([SPEC.md, Additions bounded by call count](../../SPEC.md#additions-bounded-by-call-count)).
- **Fused try `buffer_push`** is pending a timing decision.

## Status for new sessions (2026-12-10)

Merged into `dev` on 2026-12-10, each measured with alternating paired runs:

- #59: plain numeric operators emitted inline. Inlining the checked
  helpers too was rejected (V8 default tiering already inlined them;
  `clone_benchmark` 1.14x slower).
- #60: config-arena index pre-sized, composite key moved into the index
  (key hashes 8,160 -> 4,096, key bytes copied 126,016 -> 83,328).
- #61: cold session overhead. The interpreter digest is reused while its
  metadata is unchanged (`UNI_STRICT_REHASH=1` / `verify_executable_hash=True`
  forces a full rehash), and capture and dependency summaries are faster.
  Session requests on the edit-reuse workload: about 770 -> 610 ms;
  session/fresh 1.13 -> 0.87.
- #62: slice keys validated once per insert. The non-validating copies are
  visible only to bundled `core` modules (`export(core) fn`; E204 otherwise).
- #63: data layout step 1 (`crank_lang/frontend/compiler_data.py`: id types, `IndexVec`,
  `HashIndex`, `Interner`, `BitSet`). The frontend interns identifiers and
  operators, with artifacts unchanged.
- #64: Direct Wasm frame elision for slot-free functions, plus
  `tools/profiling/wasm_instruction_profile.py` (executed counts per opcode class, `--v8`
  inlining summary). `benchmark` -10%, `clone_benchmark` -5%.

The `perf/phase2-integration` PR combines:

- **Compile speed:**
  - `clone_ast` replaces `copy.deepcopy` in specialization and generic data.
  - `uni.py build` copies each function once.
  - Checker and parser hot paths are faster.
  - Analysis passes are faster: arena provenance gate and fixed-point
    pass skipping, fused IR verification walk, liveness, literal validation.
  - The native-only scan runs once per check, run or test.
  - Measured under load: compiler-workload phases -26%, scalability medium
    -33%. Ownership and drop insertion rose and have not been investigated.
- **Sessions:**
  - `CEmissionSession` returns the retained bundle when every source,
    import probe, runtime header and compiler identity is unchanged
    (unchanged request about 2 s -> 25 ms; opt out with
    `reuse_unchanged_bundle=False`).
  - Concrete functions carry their recheck across body edits elsewhere
    (rechecks 116 -> 37 on a leaf edit).
  - Owned lowering transfers every concrete function.
  - `SemanticSession` caches IR as immutable pickled bytes (hit copy about
    3.6x faster).
- **Direct Wasm:**
  - Operands stay on the Wasm stack.
  - Checked numeric operations are expanded in place.
  - Narrow overflow checks avoid widening.
  - Index checks are single-sided (lengths stay below 2^63).
  - Literal failures are written into the result, and small error results
    are cleared with stores.
  - Borrowing instructions per round: 7,428 -> 4,995. Packets medium now
    matches Clang Wasm, and expressions medium is 26% faster.
- **Tooling:**
  - `python3 uni.py verify --parallel` runs every shard in its own output
    folder.
  - `tools/bench/bench_changed.py --base origin/dev` benchmarks only the suites the
    changed files cover.

Tried and kept off `dev`:

| Branch | Change | Why |
| --- | --- | --- |
| `perf/wasm-traffic-profile` | local-copy post-pass | no runtime gain; Direct emission +28% |
| `perf/c-reuse-arena` | C body reuse for arena programs | sound but no gain; only scalar bodies are eligible |
| `perf/wasm-leaf-inline` | Direct leaf inliner | calls -67% on expressions, but modules +5% and emission slower; the borrowing result needs a quiet A/B |
| `perf/hash-utf8-once` | `Text`-based insert | superseded by `add_bytes_in` |

Workflow:

- Keep one ready PR at a time and the rest as drafts; batch a phase into one PR.
- Run focused tests locally; hosted CI runs the full gate.
- Judge Direct Wasm runtime under V8 default tiering, with
  `--trace-wasm-inlining` counts.

## Next actions

1. **Session discovery.** A `SemanticSession` hit still re-parses and
   resolves every module. The stored `DependencyManifest` records every
   discovery input, so a verified hit could skip discovery. This changes the
   "fresh discovery on every request" contract, so decide it first.
2. **Edit reuse.**
   - Function reuse is still limited to scalar signatures (13 of 129 on
     the edit-reuse workload).
   - Image capture and thaw cost more than the checks they skip, so wider
     reuse needs a cheaper replay format.
   - Arena provenance and source checking are now the largest per-request
     phases.
3. **Arena provenance.** Fold the enforcement run into the last fixed-point
   run, about 40% of the remaining runs. The worklist iterates a set of
   strings, so the order of function runs depends on `PYTHONHASHSEED`.
   `owner_summary_updates` has been stable so far, but nothing guarantees it.
4. **Direct Wasm.**
   - Expressions medium is still about 3x slower than Clang Wasm. Most of the
     gap is calls V8 never inlines because inputs finish in Liftoff.
   - Remaining calls include `skip_space` (25K on medium); a leaf inliner
     with loops slowed first calls.
   - Measure `perf/wasm-leaf-inline` on a quiet machine with `tools/bench/bench_changed.py`.
5. **Ownership and drop insertion.** Investigate why these phases rose on
   the integration branch.
6. **Data layout step 2.** Hash-consed `TypeId` table, then a flat AST with
   side tables ([compiler data layout](../internals/compiler-data-layout.md)).
7. **Library.** The config-arena reference ports still copy the composite
   key into a separate stored key.

### Large config-arena library measurements

The medium input (23,339 bytes) showed four rehash calls accounting for
85,632 of 847,960 explicit bytes copied in a warmed Direct Wasm invocation.
On the large input (194,973 bytes, 2,048 entries), instrumented inclusive
median times were:

| Operation | Native | Direct Wasm |
|---|---:|---:|
| UTF-8 validation | 0.598 ms | 0.867 ms |
| Byte hashing | 0.960 ms | 2.121 ms |
| Rehashing | 0.945 ms | 2.923 ms |

Rehashing includes nested hashing, so the rows overlap. Instrumentation
increased native process time by 19.8% and Wasm invocation time by 38.1%.
The ordinary paired index experiment will measure the achievable speedup.

### Recent compiler and Direct Wasm results

Native objects missing from the cache now compile concurrently, bounded by
`UNI_NATIVE_JOBS` (default: available CPUs; `1` restores sequential
materialization). Objects, receipts, `build.json` and failure cleanup are
published in unit order, so results match a sequential build; the earliest
failing unit reports deterministically. The compiler identity probe now
overlaps the include scan. On `examples/compiler-workload` (10 units, 16
CPUs, three local runs, not a controlled benchmark) median cold native build
time fell from 1,038 to 521 ms; unchanged builds stayed within noise
(342 vs 365 ms). Reusing linked artifacts was investigated and rejected:
startup objects, `libgcc.a` and shared-library resolution found by linker
search cannot be fingerprinted without the driver trace, and the possible
saving was about 15 ms per artifact.

The private, uncached loader can transfer eligible ordinary function trees
into generic-data expansion in [#55](https://github.com/CristianNichifor/crank-lang/pull/55).
Public checker inputs and exposed or cached parse trees retain their copying
boundaries. On the 2,056-line connected workload, direct root copies in
`GenericData.run` fell from 116 to 21 per request. All four scenarios
matched fresh canonical IR and complete C bundles. In three alternating
pairs per scenario, candidate `83f9db3` was faster than baseline `67a9378`
in all 12 comparisons.

| Median artifact emission | Baseline | Candidate |
|---|---:|---:|
| Cold | 1.177 s | 1.094 s |
| Unchanged | 1.263 s | 1.073 s |
| Leaf-body edit | 1.312 s | 1.139 s |
| Signature and caller edit | 1.280 s | 1.009 s |

Median whole-worker peak RSS fell from 72.8 to 67.3 MiB. A separate small
config-hashed-report comparison was inconclusive (509 vs 515 ms).

[#53](https://github.com/CristianNichifor/crank-lang/pull/53) merged as
`67a9378`. Both `Text.as_bytes` and `owned_list.as_slice` dropped a
16-byte descriptor copy and a 16-byte frame. Across nine alternating
pairs, the median candidate/baseline guest-time ratio was 0.894 (range
0.788–1.012). The candidate was faster in eight pairs. The measured fourth
call included construction, borrowed reads and cleanup.

[#52](https://github.com/CristianNichifor/crank-lang/pull/52) merged as
`fb34666`. On the same connected compiler workload, transferring privately
owned functions with scalar inputs and a scalar error-union result removed
80 whole-function copies per request. Across three pairs, median emission
on `5ba8bfb` versus `52dcacc` was 1.546 → 1.293 s cold, 1.555 → 1.343 s
unchanged, 1.551 → 1.325 s after a leaf edit and 1.409 → 1.382 s after a
signature and caller edit.

[#51](https://github.com/CristianNichifor/crank-lang/pull/51) merged as
`5ba8bfb`. Artifact-only C emission checks compiler identity at request entry
and again before publication. Source and import validation still run during
staging. Drift during C generation invalidates the session before either cache
can publish. On the connected fixture, executable hashes fell from four to two
in all four scenarios. Across three paired rounds comparing `a29b632` with
`a5e85e2`, median unchanged emission fell from 562.9 to 220.0 ms.
Individual times varied widely. Whole-worker peak RSS was about 34 MiB.

[#50](https://github.com/CristianNichifor/crank-lang/pull/50) merged as
`a29b632`. Straight-line `i32` callers of eligible generic helpers can reuse
the current request's checked body. The connected record, enum, owner and
generic fixture saved one thaw on its unchanged caller. Source checks and
observed deep copies stayed at one each. Tests cover specialization reordering,
import retargeting, constraint changes, rollback, and fresh IR and C parity.

[#48](https://github.com/CristianNichifor/crank-lang/pull/48) merged
into `dev` as `321fef0`, with all 22 CI checks green on x64 and ARM64. Artifact-only
C emission now reuses straight-line `i32` callers of ordinary, independently
certified call-free `i32` helpers. Helper source revisions and current resolution
are checked before replay. Concrete checking, ownership, origins and final
verification remain fresh. The 11 focused tests include dependency edits,
import retargeting, diagnostic parity and rollback. This slice has not yet been
benchmarked; the measurements below cover #46 and #47 only.

The targeted 10,000-line straight-line scalar artifact comparison of
`705f6f3` and `90ce7a1` (three paired rounds across #46 and #47) measured
median cold requests at 4.275 → 2.966 s, unchanged at 3.207 → 2.478 s, and
one-leaf edits at 2.831 → 2.210 s. Median whole-worker peak RSS was
154.4 → 118.5 MiB. This isolates an eligible workload, not general incremental
compiler performance or either change's individual effect. The raw receipt is
local and unarchived at `/tmp/crank-scalar-replay-705f6f3-90ce7a1/summary.json`.

## Current execution priority: performance

The sections below retain the implementation history. Current work prioritizes
measured compiler and runtime costs over language expansion:

1. Reduce cold persistent-session overhead, starting with profiles of snapshot
   capture and repeated compiler walks. Preserve mutation isolation, complete
   dependency validation, and atomic publication of successful cache entries.
   On the 2,056-line connected workload a cold `CEmissionSession.emit` cost
   about 126 ms more than a fresh compile with C generation (medians of five
   noisy pairs). Session-only costs:
   - **Compiler identity check:** about 169 ms. Each check hashes the 30 MB
     Python executable, about 80 ms, and the check runs twice per request.
   - **Dependency summaries:** 95–150 ms.
   - **Source-certification hooks:** 80–170 ms.
   - **A repeated `native_only_feature_token` walk:** about 11 ms.

   Snapshot capture costs nothing on this path. The checked dependency facts
   and call edges now share one walk (95 → 60 ms in isolation). The identity
   check is the largest remaining item. It could reuse the digest while the
   file's metadata (including change time) is unchanged, or hash in the
   background before publication. Tests currently pin a full rehash at
   request boundaries, so that is a policy decision.
2. Improve unchanged and single-function edit reuse. Measure cold, unchanged,
   leaf-body, and interface-edit requests separately; scalar reuse does not prove
   aggregate-heavy applications benefit.
3. Reduce Direct Wasm memory traffic on the allocation-free borrowing workload.
   Use emitted instruction evidence and differential tests to select changes;
   timing differences alone do not identify their cause. Evaluation order,
   aliasing, checked arithmetic, bounds checks, and cleanup remain mandatory.
   Immutable, non-address-taken slice parameters and `let` views are now read
   in place instead of copied, so a read iteration (`verify(1000)` minus
   `verify(0)`) makes 4 instead of 19 `memory.copy` operations. Five
   paired runs on a busy machine put the fourth-call guest-time ratio at
   0.884 (range 0.837–0.936). Clang Wasm runs about 1,269 instructions per
   iteration against Direct's 9,212. Most of the remaining gap is about 413
   out-of-line checked-arithmetic and comparison helper calls with their
   frames. Inlining them was tried and rejected. It cuts helper calls per
   `benchmark` iteration from 224 to 57 and is faster when V8 cannot use call
   feedback (Liftoff only: `clone_benchmark` 0.70×; TurboFan without
   feedback: 0.94×). Under default dynamic tiering, V8 already inlines the
   small helpers from Liftoff feedback, and removing 32 small functions
   shrinks its per-caller inlining budget. In `bytes_digest_clone` the
   budget fell from min(3274, 6212) to min(1438, 790) TurboFan nodes, so V8
   inlined 12 instead of 137 callees, and `clone_benchmark` ran 1.14× slower
   (`benchmark` 0.99×). Plain numeric operators are emitted inline;
   checked helpers stay out of line. Judge Direct Wasm runtime changes under
   default tiering, and record `--trace-wasm-inlining` decisions with the
   timings.
   The module-compilation variance is a one-time V8 cost of about 3.4 ms. It
   hits the first module in a fresh process that V8 compiles in parallel,
   which happens only under forced eager compilation of modules with many
   functions (Direct defines 21–38, Clang one or two). With Node's default
   lazy compilation the expression module compiled in 0.30 ms (Direct) vs
   0.24 ms (Clang), and guest time is unaffected. Report eager compile time
   as two-mode; fewer small helpers would also avoid it.
4. Optimize library hashing, validation, copying, and collection layout only
   when profiles show they dominate representative workloads.

Recent compiler work removes final snapshot capture from artifact-only emission
and native session builds, and removes a duplicate verifier traversal from the
private C-emission handoff. Inspectable `compile()` snapshots and public IR
verification remain intact. Dependency fallback propagation now uses a reverse
call-graph worklist; this bounds that propagation step, not total dependency
summary construction, whose transitive closures remain explicit. These changes
need frozen paired measurements before claiming a cold-build speedup.

Session requests now materialize final dependency summaries only for staged
reuse candidates. All functions still contribute checked facts, direct edges,
identity checks and fallback propagation. The public summary API remains
complete. Native-only reuse gating consumes the Lowerer's existing source
evidence before replay; generic-data programs retain a conservative source
precheck. These changes remove redundant work without broadening reuse.

Authorized scalar replay hits also avoid repeated literal validation and, for
calls to by-value scalar targets, repeated origin enforcement. Authorization
comes from the previously successful producer-owned entry, unchanged source
identity/revisions and current specialization-recipe validation. Mutable or
read-only borrowing callees retain origin enforcement. Cold functions, misses,
view-summary fixed points, binding/liveness, arena provenance and final IR
verification remain checked. This changes the production session path; the
private immutable-analysis pilot below is a separate migration experiment.

Generic replay preflights target revisions, current call resolution and
substitutions before using a cached body. Serialized hits thaw the body.
The compact path in #50 uses the current request's freshly checked nodes.
Both paths preserve specialization order and remap generated names.

The production session also skips source body checking for unchanged,
certified call-free scalar functions with nongeneric signatures. Admission
requires the intrinsic-only nominal namespace, no generic-data rewrite, and no
native-only source evidence. Source declaration, signature and global checks
remain fresh. An admitted body still thaws once, and lowering consumes that
same root before it would copy the source function. This removes a body-check
visit on eligible hits.

Artifact-only C emission can also avoid that thaw and body copy for certified
straight-line `i32` functions. It stores an immutable shape instead of the
lowered image, validates the newly parsed body against that shape, and restores
scalar type annotations onto the current request's own nodes. Later passes
still run on a complete mutable IR and verify it before emission. Inspectable
compilation and native builds use the ordinary fallback. Parsing still runs
on every request.

The next architectural boundary is immutable function structure with phase-owned
analysis state. Reuse still reruns global passes, and other hits reconstruct
mutable bodies. Changing serialization alone cannot eliminate that cost.
Broader incremental checking requires complete layout, generic-body, provenance and effect
dependencies, with conservative fallback for analyses not yet decomposed.

The [immutable analysis pilot](../internals/immutable-analysis-pilot.md) isolates
straight-line scalar binding and liveness behind a private test adapter.
One binder visits the normal function order and keeps binding IDs and
liveness facts request-local. A compatibility adapter writes the results
onto checked IR for existing consumers.

The remaining migration proceeds in dependency order:

1. Move the next required analysis consumers behind explicit interfaces. Preserve
   origins, allocator provenance, cleanup and diagnostics before removing any
   compatibility projection or replay thaw.
2. Use complete checked dependency edges to drive selective rechecking. A body
   edit must skip unrelated work; an interface, layout, generic-body or inferred
   effect change must invalidate every affected consumer.
3. Validate those boundaries on a connected application with records, enums,
   owners and generics, then take bounded cold/unchanged/edit measurements on a
   frozen revision. Until then, production source-body reuse remains limited
   to the certified scalar case above.

Use short focused tests during implementation, hosted correctness gates, and
bounded paired benchmarks on a frozen revision. Report compile/emission,
native compilation/linking, guest execution, startup, and whole-process memory
separately where measured. A reduction in instruction count is not by itself a
runtime speedup, and cumulative worker RSS is not isolated cache memory.

The bounded self-hosted lexer/parser remain available, but further semantic
checking, control flow, and module expansion are deferred until the performance
foundation improves. Broader ABI expansion, SIMD, concurrency, and hardware
features are also outside this immediate work.

## Foundation implementation history

1. **Implemented: bounded integer comptime.** `comptime N: usize`, affine array
   lengths, explicit `where` requirements, conservative proofs, concrete rechecking,
   specialization reuse and hard limits. See SPEC.md for the supported subset.
2. **Implemented: enums and exhaustive statement matching.** Tagged unit/payload
   variants, structural equality, consuming matches for owners, and immutable arm
   bindings. Matches lower through the existing ownership/origin/cleanup passes.
   Guards and match expressions remain
   outside this subset; see SPEC.md.
3. **Implemented: structured backend planning primitives.** Storage schemas drive
   C declarations, native64/wasm32 layout metadata, and compile-time ABI assertions.
   Numeric and access plans specify arithmetic, casts, indexing, and range checks.
   Evaluation recipes order operands, constructors, argument staging/handoff,
   assignment snapshots, returns, moves, short-circuit branches, and loop-condition
   temporary cleanup. Typed destruction plans and a lexical scheduler define
   aggregate destruction, deferred calls, and scope exits independently of C text.
   These are reusable per-operation recipes, not a fully lowered target-independent
   program, flat indexed IR, or stable aggregate ABI. Control-flow and intrinsic
   rendering still live in the C emitter.
4. **Implemented: experimental direct Wasm.** Stages 1–5 are implemented as an opt-in
   backend; Clang remains the full-language reference and default. Follow the stages
   below, rejecting unsupported concrete functions with `W001` rather than silently
   falling back. Full-subset compatibility gates any change of default.

| Stage | Status | Scope and gate |
|---|---|---|
| 1. Scalars and control flow | Implemented, experimental | Direct binary encoding; all numeric scalars, bool/void, checked arithmetic/casts, local bindings, calls/recursion, if/while, break/continue, short circuits, scalar assertions and sqrt. Differential tests against Clang. |
| 2. Aggregates and addressable storage | Implemented, experimental | Fixed arrays, non-owning records/enums, exhaustive matching and structural equality, mutable references, slice views/ranges, and for-loops. Internal aggregate arguments use snapshot pointers; results use a hidden out-pointer. Addressable frames use a bounded, 16-byte-aligned shadow stack; bounds checks precede address narrowing. Normal returns restore frames; public scalar entry wrappers reset the stack for reuse after traps. |
| 3. Error unions | Implemented, experimental | Non-owning `!T`/`!void`, nested unions, implicit successes, `fail`, `try` propagation and lazy `catch`, with tagged memory results through the existing out-pointer ABI. Immutable UTF-8 strings live above the reserved stack. Error-returning main preserves output/status through a minimal diagnostic import; bounds/arithmetic traps remain uncatchable. |
| 4. Ownership and cleanup | Implemented, experimental | Numeric zero-initialized buffers, explicitly filled copyable aggregate buffers and independent clones, checked growable heap with first-fit free-list reuse, explicit moves, recursive owner destruction and deferred calls. Shared cleanup plans cover normal exits, returns, break/continue and try propagation; traps bypass cleanup. |
| 5. Capabilities and host I/O | Implemented, experimental | Hidden trailing context pointers, scoped value frames, captured deferred contexts, print and synchronous byte input/output through the existing env host contract. Host callbacks reject same-instance reentry; browser input/output and a SpiderMonkey harness validate portability. WASI remains a separate integration choice. |

Checks accompany the feature that needs them: arithmetic overflow/division/shift/
cast checks are in Stage 1; indexing/range checks arrive with Stage 2 arrays and
views. Scalar-only modules still omit linear memory and the stack-pointer global.
Stage 2 reserves `[1024, 65536)` in one fixed memory page; exhaustion traps.
Stage 3 extends initial memory above that page for immutable string data. Its only
host import is `env.write` when main returns an error union, for unhandled-error
diagnostics. Stage 4 places a growable heap above static data and reuses freed
blocks without splitting or coalescing. Each allocation is limited to 64 MiB;
failed growth returns a language error. Traps do not unwind owners, and resetting
the shadow stack does not reclaim trapped heap allocations. Stage 5 supports the
existing print/read_stdin/write_stdout operations; HOST-ABI.md defines their
synchronous contract. Filesystem/network APIs, WASI and a public aggregate ABI
remain future work.

## Differential validation gate

`python3 uni.py verify` attempts direct generation for every valid execution/trap
fixture in the existing conformance suite. Every supported module is compared with
Clang Wasm (debug and release, including trap fixtures), using identical inputs in
Node's built-in Wasm engine. Unsupported modules and their `W001` reasons are
recorded separately in `outputs/conformance/report.json`; other compilation or
execution failures fail verification. Known-supported fixtures are pinned against
silent coverage loss, and zero executed comparisons never count as a pass. Tests
also compare parameterized exports,
all numeric cast pairs, boundary traps, and deterministic seeded scalar programs.
Stage 2 coverage includes aggregate evaluation snapshots, padded/nested layouts,
active enum payloads, mutable slice descriptor rebinding, borrowed subarray returns,
recursive aggregate returns, loop exits, stack exhaustion, and reuse after traps.
Stage 3 covers nested error conversion, cross-payload propagation, early-exit
evaluation order, lazy/void catches, repeated internal unwinds, static string bytes,
and exact failed-main output/status. Exit fixtures check expected nonzero statuses
as well as output, so a runtime trap cannot substitute for a language error.
Stage 4 covers actual memory-growth failure, free-list capacity reuse, independent
clones, recursive owner transfers, pending argument cleanup, deferred calls and
normal/early exits. Repeated exports check that successful and error-returning
invocations leave no live allocations.
Stage 5 covers scoped contexts and deferred context capture, exact print formatting,
binary output ordering, chunked input, read/write failures, actual growth failure,
malformed callbacks, same-instance reentry rejection and reuse after traps.
Differential comparisons also check the amount of input consumed.

Compare exact integer results, floating-point bits including signed zero, output,
and return-versus-trap outcomes. Compare NaN classification rather than payload bits,
and do not compare engine-specific trap text. The core specification permits multiple
[NaN results](https://webassembly.github.io/spec/core/exec/numerics.html). This is a
bounded differential corpus, not exhaustive fuzzing. The host I/O tests also run
Clang and direct modules through SpiderMonkey when GJS is available, using a custom
synchronous env adapter. Wasmtime/Wasmer are not installed; WASI adapters and broader
second-engine corpus coverage remain future validation work.

Measure frontend, emission, target compilation/linking, and guest startup separately.
Direct emission invokes no external compiler. A sub-10-ms direct
Wasm build is an experimental target for small inputs, not an existing guarantee.

Self-hosting follows adequate collections, strings/interning, file I/O, compiler
representation, and bootstrap reproducibility. Enums alone do not provide these.

## After direct Wasm parity

Keep the direct backend opt-in while expanding differential fuzzing, engine coverage
and representative compile/runtime benchmarks. Completing the five lowering stages
does not establish a stable public ABI, production safety guarantees or embedded
memory targets.

The next architecture work is explicit runtime/resource profiles: allocator and
resource selection, bounded-memory operation and host-provided authority. Current
`IO {}` is an empty marker, not a pluggable runtime or an unforgeable permission.
Async suspension, cancellation and structured concurrency require a separate
lifetime/execution design. WASI and Component Model interoperability require
explicit adapter and ownership contracts. Collections, strings/interning, file I/O
and compiler data structures remain prerequisites for self-hosting.

## Real-program foundation baseline

The expression evaluator and binary packet report now run through the interpreter,
native code, Clang Wasm and direct Wasm. Equivalent C, Rust, Go and Zig ports share
protocols and independent expected results. `tools/bench/benchmark_programs.py` validates
outputs before timing native processes and separates Wasm guest execution from
host startup and compilation. See benchmarks/programs/RESULTS.md and its archived
raw report for the first local measurements. These two workloads are a baseline,
not general language-performance evidence.

The programs exposed a C backend private-symbol collision, now fixed by isolating
private function identifiers from runtime symbols. Public export ABI naming is
unchanged. Fixed-capacity owning buffers now track initialized prefixes, and scoped
borrowed matching/traversal support read-only visitors. General growing collections
remain foundational design/implementation work; concrete generic records/enums are implemented.
Use the measured runtime gap between direct and Clang Wasm to guide profiling and
shared lowering improvements; preserve checked semantics and the differential gates.

The first measured optimization promotes non-address-taken scalar parameters,
bindings and read-only loop elements to Wasm locals. Mutable references retain
addressable storage, and deferred reads preserve lexical binding identity.
Native builds can select only the executable with `--native-artifact exe`.
See [the paired measurements](../../benchmarks/programs/SCALAR-LOCALS.md) for fresh and
warmed execution, build times and remaining variation. The next performance step
is investigating module-compilation variance and measuring small-helper inlining
or further memory-traffic reductions against the expression workload.

Scalar error returns now construct eligible successes and failures directly in
the caller's existing result slot, preserving the ABI and evaluation-before-cleanup
ordering. [Profiling](../../benchmarks/programs/error-results-profile/README.md) confirms
512,415 fewer copies per large expression input and no unreachable functions in
either workload. [Paired measurements](../../benchmarks/programs/ERROR-RESULTS.md) establish
smaller code and frames, but do not establish a runtime speedup; medium first-call
performance and Node module-compilation variance remain unresolved.

## Collection storage: copyable and owning buffers

`buffer_fill(count, value)` now extends owning buffer storage to concrete copyable
records, fixed arrays, copyable enums and bool as well as numeric scalars. Each element and clone
is independent; the numeric zero constructor and existing origin/destruction rules
remain intact. The [byte histogram](../../examples/record-buffer.crk) uses record buffers
across the interpreter, native code and both Wasm backends.

`buffer_reserve(Item, capacity)` and `buffer_push(mut items, item)` add fixed-capacity
collections of admitted copyable elements and finite nested owning records, enums, arrays and buffers. An initialized prefix,
typed destruction and consuming insertion preserve ownership on success and
failure. The [chunk collection](../../examples/owning-buffer.crk) demonstrates transfer
and read-only scalar projection. [Owning-buffer contract](../reference/owning-buffer-test-contract.md)

`buffer_pop` now returns the last initialized element, while explicit `buffer_grow`
relocates the committed prefix and preserves the source on allocation failure.
The [growth example](../../examples/owning-buffer-growth.crk) exercises both primitives.
This does not complete arbitrary owning-element storage or generic collections.
Replacement, indexed extraction and deep clone remain future work. Nested owning
elements now reuse the existing recursive destruction and relocation plans. Scoped borrowed enum matching and read-only owning
buffer traversal now expose contents without consumption. Explicit concrete generic
records/enums now share those rules. [Buffer contract](../reference/buffer-foundation.md) and
[proposed resource profiles](../reference/resource-profiles.md) distinguish the implemented
slices from future requirements.

The nested-storage extension passed 923/923 conformance cases, compiler units,
87 native sanitizer cases and 496 Direct/Clang entry comparisons across 119
supported fixtures. Its iterative classifier rejects excessive depth consistently
in both declaration orders, including 3,000-level chains. No backend, allocator
or descriptor changes were needed. Replacement semantics remain unresolved and
are not part of this verified slice.

## Enforced modularity: freestanding kernels

The freestanding milestone provides an import-free, heap-free Wasm kernel with
artifact evidence and [separate compile/runtime measurements](../../benchmarks/freestanding/results/ad7a5b1/report.md). The
[freestanding build contract](../reference/freestanding.md) limits this to Wasm; it does
not claim native bare-metal support or a maximum stack bound. Hosted behavior
remains the default.

The fixed [Wasm memory budget](../reference/bounded-memory.md) bounds one instance domain
without changing the allocator ABI. Scoped borrowed collection elements and
matching now have a [visitor example](../../examples/borrowed-visitor.crk). Concrete generic records/enums now have a [numeric and owning example](../../examples/generic-data.crk)
and a [bounded contract](../reference/generic-data-contract.md). Generic functions over these data shapes now support the library-defined
[FixedBuffer](../../core/fixed_buffers.crk), with filled construction and checked copying
access for eligible copyable elements. Owning buffers now provide last-element extraction and failure-safe explicit growth.
The library-defined [List](../../core/owned_list.crk) now wraps these primitives for
admitted copyable and nested owning elements. Its checked geometric growth policy retries the exact
minimum once after a larger allocation fails, preserving the existing collection
and releasing the offered owner on final failure. Repeated exact fallback can
still cause quadratic relocation. Capacity inspection reads the existing logical
descriptor. The storage extension migrates every Buffer to data/length/capacity,
while slices and public scalar exports retain their existing ABI. Call-scoped
mutable projections lock the containing root; deferred projections resolve their
address at cleanup. Complete-local copyable moves preserve their source.
See the [operational contract](../reference/operational-contract.md).
The [owned packet reporter](../reports/owned-packet-report.md) validates binary input,
borrows the collected payloads and consumes records in reverse order. No compiler
changes were needed for this library/program slice. The [ByteBuf foundation](../reference/byte-builder.md) now supports owned binary construction,
clear/reuse and zero-copy finish, demonstrated by the binary chunk joiner.
The [UTF-8 validation library](../reference/utf8.md) now checks byte slices without heap or
host dependencies, with a byte-preserving CLI/Wasm witness. Validation alone does
not establish a persistent Text invariant: mutable backing can change afterward.
The [configuration-parser reference program](../reports/config-format.md) now combines
these libraries without compiler changes: owned source-order entries, decoded
values, typed original-byte spans and bounded-memory error recovery. Its format
is deliberately smaller than TOML; duplicate checking is currently quadratic.
[Equivalent configuration benchmarks](../../benchmarks/config/RESULTS.md) now cover
C, Rust, Go, Zig and all compiled Unified backends with frozen source/input hashes
and exact oracle checks. The [experimental source package](../guides/mvp-quickstart.md)
provides minimal reproducible archive and build/smoke commands; it is not a stable
release. The [native diagnostic profile](../../benchmarks/config/profile/FINDINGS.md)
now localizes most of the measured native gap to duplicate comparison, with
allocation/read/UTF-8 costs much smaller in these probes. Native `[]u8` equality
now uses length-guarded, empty-safe memcmp while Wasm retains its existing loop.
The [paired experiment](../../benchmarks/config/native-byte-equality/RESULTS.md) records
a 1.744× median paired native process speed ratio on the configuration workload
after the full sanitizer gate. Hashed collections remain a route out of quadratic
duplicate lookup; Wasm allocator profiling remains a separate experiment.
Introduce an owned Text type only with enforceable construction and mutation rules.
Measure the collection policy against real workloads before making throughput claims. Lexically replaceable allocators need owner-domain
provenance and domain lifetime checks. Reflection and application libraries should
provenance and domain lifetime checks. Reflection and application libraries should
follow these foundations rather than become compiler-specific services.
