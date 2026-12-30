# Roadmap

This page says where the language stands, what comes next, the targets and the
standing rules. What was done and decided before is in the
[roadmap history](docs/history/roadmap-history.md).

## Where the language stands

- The [#290 qualification](docs/status/qualification-290.md) of 2026-12-23 closed the
  [completeness checklist](docs/status/completeness.md) and the
  [general-purpose plan](docs/design/general-purpose.md) for Linux, macOS and Windows
  across four backends, with recorded exclusions for that tree.
- [What works, and its limits](docs/status/capabilities.md) goes by area. The
  [readiness checks](docs/status/production-readiness.md) link the qualification matrix,
  [#388 platform limits](docs/status/production-readiness.md#ci-coverage-for-388)
  and [results through #487](docs/status/production-readiness.md#evidence-through-487).
- Every [design page](docs/README.md#design) starts with its status.

Selected changes from #290 through [#458](https://github.com/CristianNichifor/crank-lang/pull/458) (`a7dbf475d`).

| Area | Change |
| --- | --- |
| Language | Borrowing from collections, range loops and inference (#291). Errors that carry data (#331). A private C pointer in a type with a cleanup (#335). Owner replacement, field moves and `defer` on storage owners (#329, #337). Host token storage checks (#338). Shared `match` arms and text patterns (#341, #363). Shared reference fields in ordinary and generic records (#355, #442). Reassignable local views and disjoint field loans (#366). Checks for unread errors and base trait identity (#367, #368). |
| Library | Text output helpers (#326). Several child processes and `run_inherit` (#330, #332). Directory entries opened by place (#336). `core:listener` (#345) and Linux [`core:server`](docs/reference/server.md) (#362). Experimental native Linux [TLS client](docs/reference/tls.md) (#371). Bounded read callbacks (#372), [bounded line reading](docs/reference/lines.md) and iteration over terminated byte records. |
| Programs in Crank | A formatter and a build tool (#328), with `--jobs` (#333). A type checker (#342). The persistent HTTP service on `core:server` (#370). `https_get` (#371). Optional SQLite index for the [documentation site](applications/doc_site/README.md#persistent-page-index) (#372). [JSON Lines query](applications/jsonl_query/README.md) filters streams and projects fields. [Gzip and SQLite](docs/reports/native-streaming.md) process tenfold input sizes under a fixed memory limit (#387, #390). |
| Tools | `crank check --watch` (#324); faster editor answers and one error per mistake (#327); `crank check --json` from the cache (#307). Namespace shadowing errors point to the import (#379). [Editor and native watch comparisons](docs/reports/build-watch.md) check real projects and a generated workload against fresh builds (#384, #386). Workspace reference searches recheck [import resolution](docs/guides/editor-projects.md) for unopened files (#391). |
| Compiler speed | Cheaper checks and emission (#292 to #321); opt-in parallel parsing and C emission (#304); lowered modules and C text kept between edits, off by default (#322, #323). [Module comparisons](docs/design/session-parity.md) cover edits, lowering and C emission (#376–#378). The C emitter reuses fragments independently of legacy compiler sessions (#383) and shares call-cycle analysis across inlining and stack decisions (#444). |
| Generated code | Size and work budgets for Wasm (#301); leaner Direct Wasm (#337) |
| Correctness checks | Nightly safety tests (#360). Generated disjoint field loans checked against a model (#369). Generated programs combine language features with expected output and diagnostic checks (#372). The compiler refreshes transitive imports and distinguishes sibling mutable iterator specializations across edits (#388). |

[Streaming applications](https://github.com/CristianNichifor/crank-lang/pull/445)
now support custom CSV delimiters, JSON Lines pagination and quiet search.
The SQLite documentation index can check its snapshot and list a subtree.
On Linux, reads from an exclusively read stdin pipe honor live token deadlines.
[#449](https://github.com/CristianNichifor/crank-lang/pull/449) added bounded
[search counts](applications/search/README.md) and Linux write deadline checks
between attempts. A blocked regular file operation can still outlast its deadline.
[Restoring missing Git and registry caches](docs/guides/local-dependencies.md#restore-a-checkout-with-several-missing-caches)
now works one cache at a time without rewriting the lock (#451).

### Recent implementation work

The [editor follow-up](docs/reports/python-compiler-priorities.md#follow-up-on-488)
breaks down module checks. The largest costs are lowering and checking.
Current language work extends disjoint view proofs to exact quotients
and reports trait, closure and pattern errors closer to the source.
The contracts view includes [visible implementations](docs/guides/module-api.md).
The documentation site and link checker share `views.leading_run` for
repeated Markdown marks.

[#484](https://github.com/CristianNichifor/crank-lang/pull/484) added bounds
proofs for indexes computed by checked subtraction from a stable slice length.
Diagnostics now trace nested references in enum payloads and comparisons.

[Task sizing](docs/reference/work.md) includes an experimental grain hint.
The compiler can use literal arguments to estimate short loops in the same
source file, while preserving mixed file and compute groups. The
[hosted results](docs/status/production-readiness.md#task-grain-and-http-progress)
show the crossover for this workload and progress with up to 1,024 active
readers among 100,000 HTTP connections.

[Incremental watch](docs/guides/compiler-guide.md#build-on-every-save)
now covers hosted Linux executables and shared libraries with supported
explicit and pinned C providers. Changing `--library-name` starts a fresh
check of the exported names. Private C imports with scalar or numeric
slice arguments can reside in dependencies. Linked Linux watch also
accepts supported record imports with layouts declared in the entry module
or kept private to the importing dependency.
Keep whole-program fallback for unsupported C interfaces
and linked projects with permission tables. The [session inventory](docs/design/session-parity.md)
records the comparison clients still needed to measure distinct cache
policies. Linux timed regular file reads can retry sequential and positioned
cache misses on supported systems. The runtime cannot universally interrupt
a syscall after dispatch.

The [offline guide](docs/guides/offline-guide.md), [public API summaries](docs/guides/module-api.md)
and [checked diagnostic edits](docs/guides/diagnostic-fixes.md) help readers
write and correct a program without consulting the complete specification.
[Project limits](docs/guides/project-budgets.md) apply on request. The compiler
suite checks [generated functions](docs/guides/codegen-budgets.md) separately.
[Input reduction](docs/guides/fuzz-inputs.md) preserves the original failing
input for replay.

[Test selection](docs/guides/test-selection.md) tracks escaping closure
callers and static table reads while executing every interpreter test.
Use the summary tool to count missed failures across saved reports before
considering any automatic skips. The [effect policy tool](docs/guides/effect-policy.md)
reports possible effects without changing language rules. A
[Zstandard filter](examples/native-c-zstd/README.md) exercises the native C
interface with borrowed slices and bounded buffers.

## Next work

1. Bring median editor opening below 500 ms on the formatter, build tool
   and KV. On a Xeon Platinum 8573C, [#494](https://github.com/CristianNichifor/crank-lang/actions/runs/52771642300)
   measured 2,154, 1,673 and 963 ms against 2,157, 1,680 and 953 ms
   for the paired base. All 15 first navigation and undo samples met
   their respective 200 ms and 75 ms targets. Compare
   [both architectures](docs/reports/build-watch.md#editor-comparison-on-the-same-runner)
   and track retained memory after close.
2. Repeat sustained KV edits across hosts. The [#494 edit run](docs/reports/python-compiler-priorities.md#follow-up-on-494)
   measured 140.4 ms on x64 against a 150 ms sustained goal. The prior
   204.5 ms result was on another CPU.
   Resolve the 1% cold overhead question with paired controls. Separate
   C generation from tool and link costs in the [compiler measurements](docs/reports/python-compiler-priorities.md).
3. Reduce Direct Wasm parsing and result traffic. The
   [paired #492 measurements](docs/reports/wasm-hosts.md) put large
   sort, split-once and log-summary at 1.294×, 1.222× and 1.196× Clang
   guest time on x64 and 1.237×, 1.161× and 1.423× on ARM64.
   Preserve the small-input cost and size limits.
4. Test bounded grain on real skewed work. The
   [40-round sweep](docs/guides/task-scaling.md#what-the-40-round-sweep-found)
   favored caps of 128 or 256 for clustered jobs. Keep the default
   unchanged. Four workers with cap 128 still lost to one on x64.
   Separate driver capacity from service saturation in the
   [HTTP comparison](docs/guides/ci.md#more-active-readers-at-fixed-http-occupancy).
   The first two orders gave different winners. Shared-port scaling remains open.
5. Extend C interoperability when a real project exercises a fallback.
   Require fresh diagnostics, IR, client and publication comparisons.
   Preserve deadline behavior under interruption, partial reads and EOF.
6. Collect [independent readability observations](docs/guides/readability.md)
   with consent. Verified blank archives establish preparation only.


The owner asked on 2026-12-25 for faster progress on both the language and its
performance. Phase A as a phase of its own is still paused (owner, 2026-12-24).
New syntax needs a design and the owner's approval.

### December 30 review and follow-up

The [specification](SPEC.md#explicit-simd) defines portable 256-bit
vectors alongside the original 128-bit shapes. Checked slice operations,
first-match masks and widening byte sums are available. Measure application
performance before choosing specialized CPU instructions.

The [long scan on #496](https://github.com/CristianNichifor/crank-lang/actions/runs/52784331440)
favored the word implementation in all 15 size and alignment cases on
each host. The [short scan](https://github.com/CristianNichifor/crank-lang/actions/runs/52784585498)
also favored words. Each long entry is the median of 15 case medians.
Short entries are median times per scan. Each case used 12 passes.

| Linux host and measure | Word | 128 bits | 256 bits | Four 128-bit blocks |
| --- | ---: | ---: | ---: | ---: |
| x64 long, GiB/s | 14.406 | 2.252 | 1.818 | 2.167 |
| ARM64 long, GiB/s | 8.823 | 1.494 | 1.317 | 0.906 |
| x64 short, ns | 8.33 | 29.41 | 37.95 | 42.84 |
| ARM64 short, ns | 9.45 | 34.91 | 44.03 | 71.80 |

Keep the word scan. Inspect linked code for mask extraction, calls and
copies, then measure newline counting and delimiter positions separately.
These trials compare implementations within each run. They cannot establish
a speedup over #495 or predict the performance of native 512-bit instructions.

| Priority | Work | Evidence to advance |
| --- | --- | --- |
| 1 | [SIMD for slices](docs/design/wider-simd.md). Use the [ASCII scan experiment](benchmarks/simd-scan/README.md) to compare checked blocks and first-match masks at both widths. | Compare visible ASCII scanning, split checksums and newline counts against current code. Verify all tails, failed stores, small inputs and generated size. |
| 1 | [Editor assistance for inferred buffer element types](docs/guides/editor-projects.md#omit-a-buffer-element-type) in the [type checker](applications/type_checker/checker/scopes.crk) and [store CLI](applications/store_cli/input.crk). | Offer a refactor only where the checker reconstructs the same type and elaboration. Keep explicit `mut`, comments and ambiguous calls intact. |
| 1 | [Transitive local collections](docs/design/collection-graph-proposal.md). Review the opt-in manifest setting. | Before enabling it, require the same imports, lock bytes, editor diagnostics and entry permissions as an explicitly flattened project. Preserve the current default. |
| 2 | [256-bit logical vectors](docs/design/wider-simd.md#batch-2-qualify-256-bits) using the existing type family. | Check scalar and packed variants across hosts. Compare two portable halves with target-specific lowering. |
| 2 | Run the [JSONL partition trial](benchmarks/task-jsonl/README.md) with skewed line lengths. | Include preparation time, preserve ordering and cancellation, and beat sequential, adaptive and capped controls across repeated runs before adding a scheduler API. |
| 2 | Index bounded per-address counts in [server admission](docs/reference/server.md) and coalesce adjacent reads in the [table pager](applications/table_store/store/pager.crk) as separate experiments. | Verify exact counts on replacement and failed accepts. For page reads measure waste, preserve memory limits and validate only requested pages. |
| 3 | [512-bit vectors](docs/design/wider-simd.md#batch-3-decide-on-512-bits). | Require a real gain over 256 bits on suitable hardware and an explicit compatibility decision for 64-lane masks. |

Keep new syntax out of the first experiments. For example, try existing
generic records with distinct tags for two [type checker IDs](applications/type_checker/checker/ids.crk)
and verify mixed-ID rejection and layout before reconsidering generic
distinct types. Keep shared-port work behind the [S4 trial](docs/design/large-servers-design.md#s4-shared-port-trial).

### Language work from real programs

Programs written in Crank show what to change. Each records what the language, the
library and the tools lacked, ranked by how much it hurt. The
[formatter](applications/formatter/README.md) and the
[build tool](applications/build_tool/README.md) were the first two. Their four main
requests are built: ownership rules that accept more safe programs, one error per
mistake, [errors that carry data](docs/design/error-data-design.md) and
[several child processes](docs/design/parallel-processes-design.md).

The [HTTP service](applications/http_service/README.md) and the
[type checker](applications/type_checker/README.md) prompted shared `match` arms and
[`core:listener`](docs/reference/listener.md). The persistent service now uses
[`core:server`](docs/reference/server.md) on native Linux (slices S1 and S2 of the
[large-server design](docs/design/large-servers-design.md)). Its Linux table can reserve up to 1,000,000
places on one thread. The [S3 macOS trial](docs/design/macos-server-decision.md)
uses `kqueue` and the same behavior tests. The [loopback trials](docs/design/macos-server-decision.md#capacity-follow-up)
reached 10,000 occupied slots on macOS and [one million on Linux](docs/status/production-readiness.md#evidence-through-458).
The Linux echo test verified a 60-second idle hold and three replacement waves.
The listener remains available
for native programs with up to eight clients.

Nongeneric records can hold [shared reference fields](docs/reference/stored-views.md#reference-fields)
since #355. A call can lend a field beside a disjoint reference field since #366.
The [formatter and build tool measurements](docs/design/reference-field-applications.md)
show where concrete reference fields simplify calls.
The [generic map iterator](docs/reference/map.md#iteration) uses shared reference
fields to lend matching keys and values to CSV ranking and HTTP compaction (#442).
[Paired Linux checks](https://github.com/CristianNichifor/crank-lang/actions/runs/52409707567)
verified exact output in all three cases. Allocation counts, measured copy bytes and
code sizes stayed equal. Executables grew by 24 bytes for CSV and 96 for HTTP.
Since #456 a helper can return a pair or key through an immutable local iterator.
The result keeps the caller’s map borrowed until its last use.

Decided against, or parked: [`Option(ref T)`](docs/design/optional-references-design.md),
[text for enum variants](docs/design/enum-text-design.md), and a keyed hash for `core:map`
([a separate keyed map](docs/design/keyed-hash.md) may come later).

### Performance work

1. Find the [task size](docs/guides/task-scaling.md) at which native
   parallelism starts to help. [Four-CPU comparisons](docs/status/production-readiness.md#native-task-scaling)
   measured 3.18–3.82× speedups for CPU-heavy work with four participants.
   Batching tiny jobs remains a priority. Continue profiling
   workloads where Crank is behind C, and Direct Wasm behind Clang Wasm
   ([baseline](#application-performance)).
2. Keep the 200 ms compiler edit and 1% cold overhead targets open.
   In [#479](https://github.com/CristianNichifor/crank-lang/actions/runs/52626188463)
   all 36 KV edits and reversals per architecture met 200 ms. Cold overhead
   remained inconclusive. The [editor comparison](https://github.com/CristianNichifor/crank-lang/actions/runs/52626188322)
   measured faster navigation but slower immediate undo. Keep measuring both
   requests and the time to open a project.
   The [#452 compiler run](https://github.com/CristianNichifor/crank-lang/actions/runs/52450062877)
   measured 134.7 ms median KV edits through hosted C and 1.16% paired cold
   overhead. The [#453 run](https://github.com/CristianNichifor/crank-lang/actions/runs/52454493998)
   measured 218.4 ms and 1.64% respectively. The runners differed. Repeat
   on matched hosts, include unchanged build tool inputs and profile
   checking and C emission separately. The [#457 measurements](docs/status/production-readiness.md#evidence-through-458)
   still differ between the paired and sustained runs.
   Preserve the [dependency checks](docs/design/private-edit-design.md#dependency-check-after-377)
   for imported facts and local captures when extending reuse.
3. [Incremental builds on save](docs/guides/compiler-guide.md#build-on-every-save)
   are opt-in on hosted Linux. Following the [#452 editor pilot](https://github.com/CristianNichifor/crank-lang/actions/runs/52450062929),
   #453 retains a bounded module store on eligible first opens. In the
   [editor replay](docs/status/production-readiness.md#ci-coverage-for-452-and-453)
   first semantic edits took 83–143 ms. In [#457](docs/status/production-readiness.md#evidence-through-458)
   first references after definition took 284–405 ms. Opening took longer.
   Measure both query orders and total time from opening. Keep comparing
   diagnostics and navigation with fresh analysis.
4. `restrict` on `mut` slices, only when a benchmark loses to C and the cause is that
   Clang cannot rule out overlap. Measured gain: at most 0.03% of the instructions
   on eight programs, each built as one C unit
   ([review, E3](docs/design/ideas-review-2026-12.md#experiments)). Risk: a silent
   wrong result where C callers pass slices that overlap, or where a reference
   leads to atomic cells. Scalar `mut` parameters have it already (SPEC.md,
   "Mutable parameter exclusivity").

## Phases ahead

| Phase | State | Scope |
| --- | --- | --- |
| A2. SIMD | Built (#242 to #267) | The original 128-bit shapes were tested on all four backends. [Portable 256-bit extension](docs/design/wider-simd.md). [First-slice proposal](docs/design/simd-first-slice.md) covers the initial type, operations, backend representation and the original Direct Wasm and count-gate questions |
| B. Language core depth | Built; the open parts are listed in each [design](docs/design/) | generics and traits (`derive`, `dyn`); pattern matching limits only if the owner reopens them; `unsafe` aliasing and provenance rules; parallel tasks on Wasm; threads beyond `task.parallel`, with a written decision and plan for Wasm threads; file and network I/O inside tasks |
| C. Library breadth | Built for #290 | process, net, random, JSON and regex modules; fs truncate, locks and metadata; small helpers |
| D. Interop and tooling | Built for #290 | WASI 0.2, lockfile, debugger variables and Direct Wasm DWARF, `crank fuzz`, ctypes generator, PGO measurement |
| E. Portability | Built for #290 | Linux, macOS and Windows, built and tested in CI on the free GitHub-hosted runners (`macos-latest`, `windows-latest`); then cross targets |
| A. Performance | Paused as a phase; single improvements go on | 1.0x C on every workload, instructions and wall time (see the [current baseline](#performance)); win back perf-debt rows; Direct Wasm against Clang Wasm lane; competitor run; SIMD measurement |
| F. Self-hosting | Not started | starts after phase A and only after concurrency, threads, SIMD and the three platforms are done and tested on all four backends (owner, 2026-12-17), and only once we are confident it benefits the language: adding features is easier in the Python compiler now; the switch is incremental; CrankOS after (kernel step K5, [kernel suitability](docs/status/kernel-suitability.md)) |

Order approved by the owner (2026-12-24): A2, B, C, D, E, the
general-purpose plan, language work from real programs, then A, then F. Self-hosting starts
only after the release and performance gates pass. Python stays the comparison oracle
during the migration. Starting points for F: [lexer](docs/internals/selfhost-lexer.md),
[parser](docs/internals/selfhost-parser.md). Phases 2 to 6 of older pages are explained
in the [history](docs/history/roadmap-history.md#old-phase-numbers).

## Performance

The correctness and performance gates apply to every change, and no budget is
raised. Use the same workloads to judge the self-hosted compiler later.

### Application performance

Keep the [per-workload target](docs/status/completeness.md) of at most
1.0× C for both instructions and wall time. Aim to beat the fastest comparable
implementation on each real workload. Report C, Rust, Go, Zig, Blood and Goose separately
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

The [#453 comparison](https://github.com/CristianNichifor/crank-lang/actions/runs/52454493955)
verified 351 timings across 13 workloads and three sizes with seven native
languages and two Crank Wasm backends. On large KV the native medians were
251 ms for Crank, 374 ms for Blood and 426 ms for C. On small KV, C took
1.29 ms and Crank took 1.97 ms. Both sizes include process startup.

[#458](docs/status/production-readiness.md#evidence-through-458) sizes the KV scan
window from the open log. In a separate paired trial, small KV went from
1.956 to 1.395 ms. Medium and large timings remained close to the base.

- In the [#444 x64 trials](https://github.com/CristianNichifor/crank-lang/actions/runs/52413515640),
  compacting adjacent KV records took 0.659× and 0.657× the previous
  time in two runs. Positional reads fell from 4,098 to 3 with both syncs and
  the file replacement preserved. Reverse-order records still needed 4,098
  reads and showed no clear timing change.
- Profile large Direct Wasm log-summary, group-by and split-once against Clang
  Wasm. Report CPU models separately. With identical Wasm binaries, the
  [first binary-trees comparison](https://github.com/CristianNichifor/crank-lang/actions/runs/52433523780)
  measured median Direct/Clang ratios of 0.805 on EPYC 7763 and 1.500 on
  Neoverse-V3. The [second comparison](https://github.com/CristianNichifor/crank-lang/actions/runs/52435346003)
  measured 1.221 on EPYC 9V45 and 1.373 on Neoverse-N2. Each used ten pairs
  on the large input. The x64 result changed direction between hosts.
- In the [#450 paired trials](https://github.com/CristianNichifor/crank-lang/actions/runs/52440520321),
  large Direct Wasm binary-trees took 10.4% less guest time on Xeon 6975P-C
  and 8.4% less on Neoverse-N2 than the previous revision. On N2 its median
  was still 1.266× Clang Wasm. Repeat on other hosts before generalizing.
- The [isolated word-count comparison](https://github.com/CristianNichifor/crank-lang/actions/runs/52421337806)
  saved 16 bytes with the unsigned comparison rewrite. All five timing intervals
  included parity. The two slower large-input medians in #444 did not recur.
- [Parsing delimiters directly](https://github.com/CristianNichifor/crank-lang/actions/runs/52421337877)
  cut CSV instruction counts by 34–40% for comma input and 44–50% for tab and
  semicolon input. Output, allocation counts and measured copy bytes matched.
  The executable shrank from 122,192 to 106,968 bytes.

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

## Standing rules

- Each new feature ships with a benchmark program under the count gate and
  differential tests on all four backends (interpreter, native, Clang Wasm, Direct
  Wasm), and costs nothing when unused.
- Each stage keeps the agreement of the backends, the rejection cases of the
  diagnostics, the checked runtime failures and the sanitizer coverage of ownership.
- Layering rule (owner, binding): `base:` = freestanding runtime (no OS);
  `core:` = stdlib on base (text, bytes, collections, io, fs, process...);
  `vendor:` = audited, content-pinned C/Wasm FFI wrappers, defined but no
  bindings until needed. File = module, private by default, `pub` to export,
  qualified imports and calls only (no `value.method()`), explicit allocators
  and capability tokens (no ambient authority). Every new module lands in its
  layer.
