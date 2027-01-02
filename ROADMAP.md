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

[Strict replacement](docs/reference/file-replacement.md) reports whether a
rename became visible before a sync failure. Hosted writers can request
a kernel lock with `file_lock.try_lock` on Linux and macOS. Optional
[range writeback and data sync](docs/reference/file-writeback.md) preserve
the need for final publication barriers. Servers can set and read back
[accepted socket options](docs/reference/server.md#accepted-socket-options)
without changing the default accept policy.

The compiler [reuses verified call edges](docs/reports/python-compiler-priorities.md)
during lowering and module checks (#499). Direct Wasm [reuses decoded
instructions](https://github.com/CristianNichifor/crank-lang/pull/500) across
optimization and verification. [Incremental checks](docs/design/private-edit-design.md)
can keep an unchanged importer after an edit beyond the generic declaration
it uses (#503). The unit of reuse is still the importing module.

[Aliases for concrete generic records and enums](docs/reference/generic-data-contract.md#identity-and-validity)
work inside explicit type arguments and `buffer.reserve` (#505). A local
type parameter takes precedence over an alias with the same name.
The editor can [omit a redundant buffer element type](docs/guides/editor-projects.md#omit-a-buffer-element-type)
when the inferred type and elaboration agree.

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
In the [#501 replay](https://github.com/CristianNichifor/crank-lang/actions/runs/52876199714),
a comment-only shared-library edit avoided relinking on both lowering paths.
A changed body or foreign object still required a link. Repeat with
interleaved saves to separate compiler changes from host variation.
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

1. Reduce full editor opening below 500 ms. Keep the
   [#565 opening replay](docs/reports/python-compiler-priorities.md#editor-opening-after-565)
   as a baseline. After [syntax previews in #574](docs/reports/python-compiler-priorities.md#editor-opening-after-574)
   and reuse changes in [#578](https://github.com/CristianNichifor/crank-lang/actions/runs/53211560269)
   and [#585](https://github.com/CristianNichifor/crank-lang/actions/runs/53230752583),
   the [#590 x64 replay](https://github.com/CristianNichifor/crank-lang/actions/runs/53243729033)
   still missed that target on all three projects. These are candidate
   medians in milliseconds over six rounds per project.

   | Project | First syntax reply | Full open | Reopen in the same process |
   | --- | ---: | ---: | ---: |
   | Formatter | 2.6 | 1,303 | 15.3 |
   | Build tool | 7.2 | 1,085 | 31.4 |
   | KV | 5.5 | 649 | 16.7 |

   The [#603 profile](https://github.com/CristianNichifor/crank-lang/actions/runs/53309313022)
   reduced traced formatter brand checking from 111 to 4.5 ms. Neither
   that trial nor the [#607 replay](https://github.com/CristianNichifor/crank-lang/actions/runs/53319269268)
   established a consistent improvement in full opening. All 36 #607
   sessions matched fresh answers but missed 500 ms. Measure source calls,
   generic substitution and bundled modules separately. Check results
   after private edits, close and undo. The [#580 restart experiment](docs/internals/editor-restart.md)
   uses an offline adapter. In the [#586 replay](https://github.com/CristianNichifor/crank-lang/actions/runs/53233254330)
   fresh processes reading validated summaries opened unchanged projects
   in 106–175 ms at the median across x64 and ARM64. Ordinary `crank lsp`
   does not use this path.

   Two #592 experiments measured different ways to reuse prior work.

   - In the [partial restart trial](https://github.com/CristianNichifor/crank-lang/actions/runs/53252866451),
     all 18 sessions matched fresh answers after a private change and
     a one-line move. Only the provider and entry needed rechecking.
     The slowest open was 449 ms. Build tool medians through navigation
     were 533 ms on x64 and 540 ms on ARM64. Measure validation by module
     before narrowing checks. Test multiple changes and shared providers.
   - In the [second-project trial](https://github.com/CristianNichifor/crank-lang/actions/runs/53252866497),
     aligning module slots with a project already open in the same process
     cut median paired time through navigation by 10–16% across six
     project and host combinations. All 54 sessions matched fresh answers.
     Only KV on ARM64 opened within 500 ms with alignment. Reverse the
     project order and measure longer sessions before adopting it.

   Both improvements require reusable state. Cold opening remains a separate target.

2. Resolve the KV edit timing differences between hosts. In the
   [#595 replay](https://github.com/CristianNichifor/crank-lang/actions/runs/53258810233),
   the candidate and base each met 200 ms on only 1 of 12 store edits
   and undos on EPYC 7763. The candidate met 150 ms on all 36 requests
   on EPYC 9V45. On Neoverse N2 all 36 met 200 ms and none met 150 ms.
   A separate Xeon 6973P-C sustained job recorded a 134.5 ms median over
   18 requests. The [second sustained run](https://github.com/CristianNichifor/crank-lang/actions/runs/53263053689)
   took 207.3 ms at the median, with all 18 requests above 200 ms.
   Both runs retained 18.91 MB. Different CPUs prevent a speedup claim against the
   [#590 replay](https://github.com/CristianNichifor/crank-lang/actions/runs/53243729011).

   In the [#607 comparison](https://github.com/CristianNichifor/crank-lang/actions/runs/53319269081)
   all 102 KV store edits and reversals met 200 ms. Only 43 met 150 ms.
   Changes on both controlled hosts were within timing variation.
   Repeat on the same hosts with independent controls. Keep the 1% cold
   overhead target open on both architectures. The first store edit
   walked 60 prior declarations. Repeated edits skipped that walk but
   still visited all 60 current declarations, as did undo. Measure that
   remaining work without moving it into cold requests. Compare IR and C
   against fresh builds. Earlier measurements cover the [#565 replay](docs/design/private-edit-design.md#hosted-565-replay-and-module-request-costs),
   [C declaration reuse in #583](docs/design/private-edit-design.md#kv-edit-latency-after-583)
   and [#588 checking changes](docs/design/private-edit-design.md#kv-timing-and-first-edits-after-588).
3. Prioritize KV and log-summary in Direct Wasm. In the
   [#594 guest comparison](docs/reports/wasm-hosts.md#word-reads-and-counted-loops-on-594),
   Clang Wasm won all four pairs on each workload. Median Direct/Clang
   guest time was 1.204× on KV and 1.106× on log-summary. Trace the
   remaining bounds checks in KV’s `m29__add` and log-summary’s
   `parse_line_from`. Separate KV CPU work from file and sync costs
   and verify identical final files.

   Log-summary executed 17,968,200 fewer instructions than the matched
   Direct base. The [#594 run](https://github.com/CristianNichifor/crank-lang/actions/runs/53256873512)
   measured 1.001× on hash-mix, compared with 1.449× in the
   [#589 profile](https://github.com/CristianNichifor/crank-lang/actions/runs/53241723313)
   and 1.073× in [#584](docs/reports/wasm-hosts.md#kv-fixed-steps-and-table-indices-on-584).
   Different hosts confound timing comparisons. Even unchanged sort
   moved from 0.935× to 1.104× between #589 and #594. Alternate both
   revisions on the same hosts with sort and split-once as controls.
   [Immediate byte search matches](docs/reports/wasm-hosts.md#immediate-byte-search-matches-on-561)
   removed 800,731 calls on log-summary. Compare guest times on matched
   hosts before inferring a speedup from instruction counts.
   The [#523 trials](docs/reports/wasm-hosts.md#cursor-replacement-and-checked-scans-on-523)
   removed two loads and two stores per cursor update. Timing gains were
   inconclusive. The shorter log-summary loop ran more slowly at the median
   in all four comparisons. #525 restored the original loop. Preserve
   the [#511 sort gains](docs/reports/wasm-hosts.md#counting-byte-matches-and-borrowing-buffer-descriptors-on-511).
   On the compiler side, [#525 inline row reuse](docs/reports/python-compiler-priorities.md#inline-row-reuse-and-compact-pruning-on-525)
   cut fresh scalar rows by 18.5% in plain builds and 15.6% with trap
   reports. Keep compact pruning opt-in pending paired instruction, time
   and memory measurements. Recording call offsets during local
   renumbering [in #537](docs/reports/python-compiler-priorities.md#plain-call-records-on-537)
   removed 36.4% of fresh instruction decodes in the plain trial.
   Include the cost of unused records when measuring wall time.
4. Compare [JSONL scheduling](benchmarks/task-jsonl/README.md#what-the-sustained-trial-found)
   on longer streams. In [#604](https://github.com/CristianNichifor/crank-lang/actions/runs/53313532034)
   cap 128 beat adaptive in all 144 warm pairs with midpoint clusters of
   256–1,024 long messages. Serial beat cap 128 in every fresh process
   case on x64. Keep the default and measure actual application batches.
   The [HTTP trial](https://github.com/CristianNichifor/crank-lang/actions/runs/53313529386)
   attributed all 25 missed sends out of 430,080 to the final timer cutoff.
   Two drivers improved overall scheduling but missed more earlier
   boundaries within 1 ms of the cutoff phase. Keep one driver as the
   baseline. This trial does not measure a server throughput limit.
   Keep shared-port scaling behind the [S4 trial](docs/design/large-servers-design.md#s4-shared-port-trial).
5. Measure the interval between C generation and publication. In the
   [#605 replay](https://github.com/CristianNichifor/crank-lang/actions/runs/53316784221)
   this cost 114–123 ms for body edits. Python clients ran faster in
   34 of 48 pairs without a clear end-to-end gain. In the
   [#590 linked replay](https://github.com/CristianNichifor/crank-lang/actions/runs/53246022207),
   [shared Python clients](docs/reports/linked-saves.md) spent 73–74% less
   time from launch through verified exit by paired median. All 96 client
   intervals improved, as did 95 of 96 save-to-exit times. Publication
   still took most of the time. Incremental shared-library body edits
   reached publication, launch and client completion at median times of 109.4, 109.7 and 132.0 ms
   on x64 and 116.4, 116.8 and 143.2 ms on ARM64. Repeat ARM64 comment
   edits where incremental publication slowed in 11 of 12 pairs. In [#527](docs/reports/build-watch.md#observed-linker-overlap-in-527)
   all 18 linker queries overlapped the driver completely. The linked
   profiles omitted total save latency. The [Zstandard watch case](tests/test_watch_linked_io.py)
   stays incremental through supported cancellation polling (#509). Extend
   C interoperability when another real project exercises a fallback.
   Require fresh diagnostics, IR, client and publication comparisons.
   Preserve deadline behavior under interruption, partial reads and EOF.
6. Collect [independent readability observations](docs/guides/readability.md)
   with consent. The [dispatch exercise](tests/fixtures/dispatch_exercise/README.md)
   separates correct behavior from an explanation of ownership. Record
   first attempts, hints and time to repair before judging readability.
7. Isolate heap and Winsock retention in the [turnover control](docs/reference/server.md#turnover-control).
   For the same 49,152 echoes, private commit grew by 280 KiB with
   [persistent peers](https://github.com/CristianNichifor/crank-lang/actions/runs/53313526688)
   and 1,320 KiB with [serial refills](https://github.com/CristianNichifor/crank-lang/actions/runs/53313523567).
   Reversing the trial order gave [260 KiB](https://github.com/CristianNichifor/crank-lang/actions/runs/53322300579)
   and [1,100 KiB](https://github.com/CristianNichifor/crank-lang/actions/runs/53322303323).
   All tracked Crank allocations were released at exit. Keep the
   512-slot opt-in limit and measure latency without instrumentation.

The owner asked on 2026-12-25 for faster progress on both the language and its
performance. Phase A as a phase of its own is still paused (owner, 2026-12-24).
New syntax needs a design and the owner's approval.

### SIMD and runtime measurements

[Portable SIMD](SPEC.md#explicit-simd) supports 128 and 256 bits. The
[record scans](benchmarks/simd-scan/README.md) added in #497 compare
newline counts and comma positions. Native byte comparisons now pack
masks with SSE2 or little-endian NEON (#498). For a count alone, #507
can sum matching lanes directly.

The [#507 trial](https://github.com/CristianNichifor/crank-lang/actions/runs/52895566594)
compared the same [newline count kernels](benchmarks/simd-scan/README.md#direct-byte-counts-on-507)
compiled with #506 and #507. The 256-bit count sped up 2.44× on x64
and 2.16× on ARM64 across 15 size and alignment cases per host. The
128-bit count was unchanged on x64 and 1.35× faster on ARM64.

Keep the word scan for visible ASCII prefixes. In the [#509 trials](benchmarks/simd-scan/README.md#visible-prefixes-before-and-after-mask-packing)
four grouped 128-bit blocks won all 15 long cases on x64. Words won all
15 long cases on ARM64. In [#529](benchmarks/simd-scan/README.md#matched-early-stops-on-529)
the 128-bit scan beat words on packed log fields in 60 of 60 candidate
pairs on x64 and 57 of 60 on ARM64. No log field reached 64 bytes.
On synthetic tails, grouped loads beat words in 59 of 60 pairs on x64
and none on ARM64.

The [#576 and #577 trials](docs/design/wider-simd.md#what-the-hosted-trials-found)
found no consistent advantage over grouped 256-bit loads for newline
counts. The original streaming log never reached a 64-byte service
load. Even with 65,392 of 65,467 calls eligible in #577, the production
word scan beat the 64-byte record on both hosts. Keep 512-bit vectors
deferred.

[Search](applications/search/README.md) now counts line feeds in complete
32-byte blocks and uses a scalar loop for the tail. This applies to gaps
between displayed matches. The [#579 trial](benchmarks/simd-scan/README.md#search-results-on-579)
led to the [#582 integration](benchmarks/simd-scan/README.md#integrated-search-results-on-582).
In the [first run](https://github.com/CristianNichifor/crank-lang/actions/runs/53222701458)
and [repeat](https://github.com/CristianNichifor/crank-lang/actions/runs/53224715809),
the integrated counter beat scalar in all 24 paired process timings per
host on each of mixed, sparse and streaming input. Median scalar/production
time on streaming input was 1.395× then 1.379× on x64 and 1.540× then
1.499× on ARM64. Short and dense inputs never reached a full block.
Keep the single-block path and watch dense-input tail latency.

Use checked line-feed search for JSONL indexing. In the [#530 sustained trial](benchmarks/task-jsonl/README.md#what-the-sustained-trial-found)
it beat the byte loop in all 864 warm comparisons. With heavy records
clustered at the start, cap 128 beat adaptive scheduling in all 96 warm
comparisons at 16,384 and 65,536 rows. Uniform and spread inputs showed
little difference at those sizes. At 1,024 rows the capped policy lost
to serial on single-batch process wall time across all three layouts on
both hosts. Keep adaptive as the default.

In the [#593 placement trial](https://github.com/CristianNichifor/crank-lang/actions/runs/53256668909),
cap 128 beat adaptive in all 288 warm pairs for a heavy block placed
at the start, midpoint or end of the input. This covers two sizes,
two hosts and 24 pairs per case using checked index search. Splitting
the block across two adaptive claims changed the result. At 16,384 rows
cap 128 won only 3 of 24 pairs on x64 and all 24 on ARM64. The cap
limits how many rows a worker takes at once. Work per thread still depends on row costs and
how many claims each thread takes.

All 16 runs of the [#506 HTTP quota trial](https://github.com/CristianNichifor/crank-lang/actions/runs/52892575955)
passed. At 8,192 connections the address index took longer to fill and
verify the table in two pairs and less time in two. It added 184–244 KiB
of measured RSS. Keep the [scan](docs/reference/server.md) as the default
and measure address churn before reconsidering the index.

| Priority | Work | Evidence to advance |
| --- | --- | --- |
| 1 | [SIMD for slices](docs/design/wider-simd.md) | Keep word scans in [log-summary](benchmarks/simd-scan/application.md) and 256-bit counts in [search](applications/search/README.md). In the [#601 dense comparison](https://github.com/CristianNichifor/crank-lang/actions/runs/53296082138), private 64-byte blocks gave paired speedups of 1.000× on x64 and 1.013× on ARM64. Compare [literal filters](benchmarks/simd-scan/README.md#literal-search-filters) separately. |
| 1 | [Transitive local collections](docs/design/collection-graph-proposal.md) | Projects can opt in to local resolution, lock checks and editor refresh. The [parcel workspace](applications/parcel_workspace/README.md) exercises migration, edits, pin repair and relocation. Use the [workspace scaling trial](docs/design/collection-graph-proposal.md#hosted-workspace-scaling-trial) to compare fresh and warm edits at three sizes. Keep direct mode for Git and registry changes. |
| 2 | [Table scan windows](applications/table_store/README.md#what-the-hosted-trial-found) | In [#601](https://github.com/CristianNichifor/crank-lang/actions/runs/53296082347) four pages beat the ordinary cache in 45 of 48 sequential pairs and lost all 48 sparse pairs. Compare the opt-in automatic window on both layouts and file systems. Keep the ordinary cache by default. |
| 3 | [512-bit vectors](docs/design/wider-simd.md#batch-3-decide-on-512-bits) | Require a reproducible application gain over optimized 256-bit code and a compatibility decision for 64-lane masks. |

The [checker ID trial](docs/design/distinct-types-design.md#checker-id-trial)
preserved layout and rejected mixed IDs. Keep the two concrete records.
The tagged version needed more declarations. Revisit generic distinct
types only if another application shows a need.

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
| A2. SIMD | 128 and 256 bits built | [Portable vectors](docs/design/wider-simd.md), checked slice transfers and [native mask and count measurements](#simd-and-runtime-measurements). 512 bits remain deferred pending application evidence and a mask design. |
| B. Language core depth | Built; the open parts are listed in each [design](docs/design/) | generics and traits (`derive`, `dyn`); pattern matching limits only if the owner reopens them; `unsafe` aliasing and provenance rules; parallel tasks on Wasm; threads beyond `task.parallel`, with a written decision and plan for Wasm threads; file and network I/O inside tasks |
| C. Library breadth | Built for #290 | process, net, random, JSON and regex modules; fs truncate, locks and metadata; small helpers |
| D. Interop and tooling | Built for #290 | WASI 0.2, lockfile, debugger variables and Direct Wasm DWARF, `crank fuzz`, ctypes generator, PGO measurement |
| E. Portability | Built for #290 | Linux, macOS and Windows, built and tested in CI on the free GitHub-hosted runners (`macos-latest`, `windows-latest`); then cross targets |
| A. Performance | Paused as a phase; single improvements go on | 1.0x C on every workload, instructions and wall time (see the [current baseline](#performance)); win back perf-debt rows; Direct Wasm against Clang Wasm lane; competitor run; SIMD measurement |
| F. Self-hosting | Frontend experiments underway. Migration has not started. | [Compare bounded subsets with Python](#before-self-hosting). Begin incremental migration only after Phase A, four-backend qualification of concurrency, threads and SIMD on all three platforms, and evidence that migration benefits the language (owner, 2026-12-17). CrankOS follows at kernel step K5 ([kernel suitability](docs/status/kernel-suitability.md)). |

Order approved by the owner (2026-12-24): A2, B, C, D, E, the
general-purpose plan, language work from real programs, then A, then F. Self-hosting starts
only after the release and performance gates pass. Python stays the comparison oracle
during the migration. Starting points for F: [lexer](docs/internals/selfhost-lexer.md),
[parser](docs/internals/selfhost-parser.md). Phases 2 to 6 of older pages are explained
in the [history](docs/history/roadmap-history.md#old-phase-numbers).

### Before self-hosting

**Current decision.** Keep Python authoritative. The
[lexer](docs/internals/selfhost-lexer.md) handles up to 1 MiB of
source. It accepts UTF-8 comments and string literals. Identifiers remain
ASCII. The [parser](docs/internals/selfhost-parser.md) handles module and
import lines, records, error declarations and functions. Its supported
subset includes qualified generic, fixed array and slice types, exported
functions with `ref` and `mut` parameters, error-union parameters, typed error returns and `using`
clauses. It accepts context declarations, `defer`, `comptime` parameters,
exported C functions with bodies and named test blocks. It also handles
ordinary enums with positional and named payloads, named error fields,
variant matches, derived equality, derived ordering and `catch` fallback
expressions. It recognizes generic records
and enums, applied constructors, function types, storage types, affine
array lengths and numeric `where` constraints. It supports trait bounds, closure
literals and owned and fallible callback types. It also handles trait declarations,
concrete and generic implementations, package visibility, constants, type aliases,
distinct types, key policies, C records, field alignment, `unsafe` blocks,
reference fields, shared and mutable results, repeated array initializers
and bound error handlers.
It parses mutable bindings, assignments, branches, `while` and `for` loops,
literal `match` arms, member access, indexing, slices, scalar casts and
bitwise operations. It handles `with` blocks, record literals,
destructuring, `fail`, calls such as `try io.read_all(mut heap)` and
the `return … catch { … }` form used by the parser. Neither prototype
accepts the full language. Use the
existing differential tests to measure the gap while the compiler stays
in Python. The [original checklist](docs/status/completeness.md) and
[#290 qualification](docs/status/qualification-290.md) describe an earlier
tree.

| Work remaining | Evidence to collect |
| --- | --- |
| Qualify one candidate revision | Run [release checks](docs/design/full-language.md#4-release-evidence) on Linux x64 and ARM64, full Windows and macOS, and the scoped Windows ARM64 probe. Verify concurrency, threads and SIMD within the supported host matrix. Record exclusions and compare portable fixtures on interpreter, native, Clang Wasm and Direct Wasm. A queued or skipped required host leaves a gap. |
| Complete Phase A | Pin the qualified tree. Compare every native workload with C on identical inputs and output. Resolve each row above 1.0× C in instructions or wall time. Report Direct versus Clang Wasm, cold builds, edits, memory and size separately. Rerun inconclusive pairs. |
| Decide whether migration pays off | Compare the maintenance cost of two implementations with measured compiler bottlenecks. Preserve the Python compiler, dependencies, flags, corpus and expected answers at one revision. Record the bootstrap steps and rollback path. |

**Preparation while Python is authoritative.** Run the
[corpus inventory](docs/internals/selfhost-inventory.md) against the lexer
and parser drivers. The [lexer vectors](tests/test_selfhost_lexer.py) now
include prefixed integers, byte literals, invalid escapes, CRLF and end of
input. The [parser comparisons](tests/test_selfhost_parser.py) include
`i8`, `i16` and `u16`. Track unsupported constructs separately from
wrong answers and resource-limit failures. In the [#533 inventory](https://github.com/CristianNichifor/crank-lang/actions/runs/53031868029)
the lexer matched Python on all five inputs. The parser matched the
scalar fixture and reported E900 at `module` on all four prototype files.
The [#536 inventory](https://github.com/CristianNichifor/crank-lang/actions/runs/53040837815)
added two module fixtures. All seven lexer comparisons and three supported
parser comparisons matched Python. All four prototype files reached
`import`. In the [#541 run](https://github.com/CristianNichifor/crank-lang/actions/runs/53052543869),
the lexer matched Python on all ten inputs and the parser matched the six
fixtures. All four prototypes reached the declaration after their imports.

The [#545 inventory](https://github.com/CristianNichifor/crank-lang/actions/runs/53060968899)
matched all 12 lexer inputs and eight complete fixture trees, including
`error` and `pub error` declarations with included error sets, plus member
access, indexing and slices. It also checked the complete declarations
before the first unsupported token in each prototype.

The [#549 inventory](https://github.com/CristianNichifor/crank-lang/actions/runs/53120712584)
matched all 15 lexer inputs, 11 complete fixture trees and four
prototype prefixes. The prefixes cover 18 declarations after
imports. Both drivers stopped at the first `mut` binding in `drive`. The lexer
stopped at the `[]u8` parameter in `has` and the parser at `[]Token` in
`prepare`.

The [#557 hosted inventory](https://github.com/CristianNichifor/crank-lang/actions/runs/53148117160)
matched Python on **24 of 24 complete files** for both lexer and parser.
That includes twenty fixtures, the lexer and parser sources themselves,
and both stdin drivers. Python still handles type checking, lowering and
code generation.

The [#560 hosted inventory](https://github.com/CristianNichifor/crank-lang/actions/runs/53154562333)
matched Python on **38 of 38 complete files** for both lexer and parser.
It covers 22 fixtures, four prototype files,
[shared error declarations](core/key_error.crk) and eleven example programs.
[Aggregates](examples/direct-aggregates.crk) now requires one complete
tree including `enum Choice`, the variant match and derived equality.
[Ownership](examples/direct-ownership.crk) adds expression fallbacks.
[Scalar functions](examples/direct-scalar.crk) and
[capabilities](examples/direct-capabilities.crk) include their test blocks.

The additional examples exercise [buffers](examples/buffers.crk),
[generic data](examples/generic-data.crk), [function values](examples/function-values.crk),
[compile-time parameters](examples/comptime.crk), [fallible views](examples/fallible-views.crk),
[owned storage](examples/owning-buffer.crk) and [UTF-8 echo](examples/utf8-echo.crk).
The echo program itself is ASCII source.

The next 17 cases include
[generic functions](examples/generic-functions.crk), [typed errors](examples/errors.crk),
eleven closure programs, the [generic bounds test](tests/pass/generic-data-bounds.crk)
and three more core modules. They exercise borrowed, fallible and owned
function types, typed and inferred closure parameters, explicit captures,
and trait bounds on functions, records and enums.

The [#564 hosted inventory](https://github.com/CristianNichifor/crank-lang/actions/runs/53163914051)
matched Python on **85 of 85 complete files** for both lexer and parser
with zero errors.

The [#567 hosted inventory](https://github.com/CristianNichifor/crank-lang/actions/runs/53174633260)
matched Python on **150 of 150 complete files** for both lexer and parser.

The [inventory](docs/internals/selfhost-inventory.md) now requires **177
complete file matches** at each stage. It covers typed handlers in
[error context](examples/error-context.crk), traits in [number](core/number.crk),
concrete implementations in [IO sources](core/io_source.crk) and
[aliases with constant lengths](tests/pass/const-alias.crk). The
comparison preserves alias spellings and initializers before substitution.

The inventory includes all explicit native imports of the nine prototype
and driver files. Seven direct imports include [host](core/host.crk)
and [map](core/map.crk). The lexer now imports [UTF-8](core/utf8.crk)
directly and accepts the original comments in that module. Eleven
additional files are transitive imports. CI resolves the imports and
checks the file lists before comparing complete token streams and syntax
trees with Python. Spans use byte offsets and columns count Unicode scalars.

The expansion to 95 inputs included [direct errors](examples/direct-errors.crk),
where `strings` combines multibyte characters and an escaped zero byte,
eight pass cases for UTF-8 and escapes, and [sync](core/sync.crk), where
handlers accept `Error!void` and `BlockError!void`. The comparison checks
decoded byte lengths as well as quoted spelling for string expressions.

Sixteen further inputs cover [distinct types](tests/pass/distinct-generic.crk)
and explicit [operation lists](tests/pass/distinct-types/ids.crk), aligned
[record fields](tests/pass/field-alignment.crk), [key policies](examples/owning-key-policies.crk)
and four freestanding examples. The parser compares syntax in `unsafe` blocks.
The inventory does not execute those blocks or check memory layout.

The inventory now covers **all 69 top-level example files**. CI checks the
list against `examples/*.crk`. The [typed ID trial](tests/pass/checker-tagged-ids.crk)
covers generic equality derived from fields, including the applied target
`Place(Tag)`. The comparison keeps the type parameters and trait bounds.
The expanded checks cover all 22 files in the [type checker](applications/type_checker/README.md)
and all four files in the [compiler workload](examples/compiler-workload/main.crk).
The checker exercises named variant payloads, constructors, field bindings,
grouped match arms and ordering derived from record fields. The parser now
handles long `else if` chains iteratively while preserving the nesting
limit for expressions and blocks.

The [#569 hosted inventory](https://github.com/CristianNichifor/crank-lang/actions/runs/53180767971)
matched **171 of 171 complete files** and all 11 pinned malformed files.
Of 100 additional parser rejects, 50 already matched. The remaining cases
included 25 diagnostic mismatches, 21 unsupported forms and four inputs
excluded for non-ASCII text outside comments and literals.

The [#570 hosted inventory](https://github.com/CristianNichifor/crank-lang/actions/runs/53183817563)
matched **171 complete files and 81 malformed sources**. The separate
survey found 23 diagnostic mismatches, three unsupported forms and four
cases previously excluded for non-ASCII input.

The [diagnostic check](docs/internals/selfhost-inventory.md#parser-diagnostics)
now pins **111 malformed sources across 33 codes**. It compares tokens
and the first diagnostic’s code, byte span, line and column. The remaining
30 cases matched in local interpreter comparisons after adding Unicode
digit handling, task expressions and bounded checks for local aliases,
constant expressions, trait methods and derived equality. Unknown names
and external declarations still require the reference compiler.

The [#572 hosted inventory](https://github.com/CristianNichifor/crank-lang/actions/runs/53191477731)
matched **171 of 171 complete files and 111 of 111 malformed sources**.
The three additions to the syntax inventory are the new checker and its
driver, plus the bound `catch` expression in
[task error handling](tests/pass/task-error-void.crk). Keep surveying
new Python parser rejects separately before adding them to the required set.

The [#575 hosted inventory](https://github.com/CristianNichifor/crank-lang/actions/runs/53204919838)
matched **174 complete syntax inputs and 111 parser diagnostics**.
The first semantic comparison matched four programs with nine `i32`
name uses and three E101 errors. Addition and boolean signatures were
explicitly unsupported in that run.

The [#581 hosted inventory](https://github.com/CristianNichifor/crank-lang/actions/runs/53220510147)
matched **174 complete syntax inputs and 111 parser diagnostics**.
The semantic comparison matched 25 programs and 43 first diagnostics.
Twelve valid programs correctly reported unsupported constructs.

The [bounded semantic comparison](docs/internals/selfhost-inventory.md#bounded-semantic-comparisons)
now covers integer arithmetic, ordering, scalar equality, boolean logic,
conditionals, mutable locals, assignments and `while` loops. Direct calls
resolve against scalar function signatures in the same file, including
forward references and mutual recursion. The comparison checks operand
sources, types and binding identities, including which declaration an
assignment updates when a loop body shadows an outer name.

The [#587 hosted inventory](https://github.com/CristianNichifor/crank-lang/actions/runs/53235399865)
matched **174 complete syntax inputs and 111 parser diagnostics**.
The semantic comparison matched 33 programs and 53 first diagnostics.
Fourteen valid programs correctly reported unsupported constructs.

The [#591 hosted inventory](https://github.com/CristianNichifor/crank-lang/actions/runs/53246212515)
matched **174 complete syntax inputs and 111 parser diagnostics**.
The separate semantic inventory recorded **53 complete matches,
74 first diagnostic matches and 20 explicit unsupported results** across
147 fixtures. Unsupported programs remain outside the checked subset.

The checker resolves each unlabelled `break` and `continue` to the nearest
enclosing loop. It tracks which
breaks can exit a `while true` loop and reports E106 for jumps outside
loops. It also checks boolean negation, integer negation and bitwise
complement against the original operands before lowering.

Fixed arrays support explicit lists, repeated initializers, local copies,
whole-array assignment, indexed reads and arithmetic updates. Plain functions
can accept and return arrays by value, including through nested calls.
The comparison checks the target declaration, element
type and length. Separate interpreter tests verify runtime bounds traps
and compare the [inventory program](tests/fixtures/selfhost-semantic-inventory-bin.crk)
against 348 combinations of bin, order size and inspection status.
The [route planner](tests/fixtures/selfhost-semantic-route-plan.crk)
checks all 60 departure minutes and both out-of-range boundaries against
an independently enumerated timetable.

The [current semantic comparison](docs/internals/selfhost-inventory.md#bounded-semantic-comparisons)
pins 178 outcomes, covering 71 valid programs, 89 first diagnostics and
18 explicit refusals. The [stock audit](tests/fixtures/selfhost-semantic-stock-audit.crk)
checks that changes to a copy leave the original intact across 960 transfers.

The [Crank project driver](selfhost/project-driver.crk) now resolves
selected imports in a bounded set of files. The [four-file test](tests/test_selfhost_modules.py)
compares six call targets with Python, including two private declarations
at identical offsets in different files. It also checks eight diagnostic
cases and ten refusals. The single-file checker still declines imports.
Next, compare more signatures and local bindings before combining these
paths. Borrowed array parameters, nested arrays, labelled jumps and
`for` loops remain outside the semantic comparison.

Python builds the prototype drivers and remains authoritative for
name resolution, type checking, lowering and code generation.

Check the current sources before reusing work from
[draft #124](https://github.com/CristianNichifor/crank-lang/pull/124).

The 500 ms editor goal, the HTTP driver comparison, the table scan window
and transitive collection migration each have their own acceptance
tests. They do not add gates to Phase F. The 512-bit vector proposal still
needs an application benefit and a mask design decision.

**Before migrating the frontend.** Expand the existing side-by-side
lexer and parser comparisons to the full qualified corpus. Compare token kinds, spelling,
byte spans, locations and errors. Inventory unsupported inputs separately.
Then compare parser trees, precedence, diagnostic codes and ranges on the
same corpus. Include compiler sources and the showcase programs. Keep
the Python path available for every comparison.

**Before changing the default.** Move checking, lowering and emitters one
stage at a time. Compare canonical IR, diagnostics, runtime behavior and
artifacts with Python. Use one fixed environment to rebuild the compiler
with its own output and compare successive generations. Reproduce clean
and incremental builds and measure the [large-build targets](#large-builds-before-self-hosting).
Those throughput targets apply to the future compiler. The [migration
sequence](docs/design/full-language.md#after-the-language-release) retains
the external Clang route.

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
