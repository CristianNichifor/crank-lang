# Production readiness checks

## General-purpose candidate

[Batch 4](../design/general-purpose.md#delivery-order) checks the following
workflows together. The [#290 qualification record](qualification-290.md)
covers the #290 merge tree, the reviewed exclusions and the limitations of
each runner. The table records the workflows from that qualification. See
[post-qualification coverage](#post-qualification-coverage-through-371),
[CI coverage for #372](#ci-coverage-for-372), [#388](#ci-coverage-for-388), [#398](#ci-coverage-for-398),
[#449](#ci-coverage-for-449), [#450–451](#ci-coverage-for-450-and-451),
[#452–453](#ci-coverage-for-452-and-453), [evidence through #458](#evidence-through-458), [host coverage through #460](#host-coverage-through-460) and
[evidence through #487](#evidence-through-487) for later changes.

| Workflow | Acceptance check | Coverage limit |
| --- | --- | --- |
| [HTTP service](../../applications/crank_http/README.md) | Concurrent requests, deadline, supervisor cancellation and refusal | The fixture handles one request per connection. |
| [KV store](../../applications/kv/README.md) | Competing writers, torn writes, repair, compaction and reopen | Cooperating writers use a lock marker. Interruption can leave a stale marker. |
| [Package client](../../applications/package_client/README.md) | Inspect permissions, move the client and rebuild offline | Uses a local registry fixture. |
| [Configuration CLI](../../applications/config_check/README.md) | Help, argument failures, JSON diagnostics and exit status | The benchmark Wasm runner supplies no arguments. |
| [Language server](../guides/editor-projects.md) | Refresh shared diagnostics after changing or closing an importer | Process task tests invoke the CLI without launching VS Code. |
| [CSV pipeline](../../applications/csv_counts/README.md) | Cross a chunk boundary, group records and drain sorted rows | Only Linux measures pipe occupancy. |
| [Wasm lab](../../applications/wasm_lab/README.md) | Reject unexpected imports and recover from canvas failures | Node simulates the canvas. The step cap applies to the bundled kernels. |
| [Simulation](../../applications/simulation/README.md) | Retry an interrupted replay with the same scheduler and trace storage | Live allocation checks can miss transient allocations. |

Use the [installation guide](../guides/local-install.md) and
[migration walkthrough](../guides/migration.md) to compare two checkouts.
The [exclusion inventory](../design/full-language.md#ci-tree-check) covers
files omitted before test discovery as well as recorded skips.

## Experimental Windows server

The [native Windows trial](../reference/server.md#windows-trial) uses
`--experimental-windows-server` and caps the table at 512 places.
Run `python -m unittest tests.test_server.Launcher tests.test_server.WindowsContract`
on Windows with Clang and record the executed cases and skips. The launcher
suite includes the default refusal.
Qualifying capacity would require measuring occupied sockets, replacement,
memory use and drain behavior under load on Windows. The
[Linux and macOS loopback results](../design/macos-server-decision.md#capacity-follow-up)
cover only those hosts.

## Post-qualification coverage through #371

The following checks cover specific features on the #371 tree (`ff42617a3`).
The #290 host and backend qualification applies to its recorded tree.

| Capability | Checks | Scope |
| --- | --- | --- |
| [Reference fields and disjoint loans](../reference/stored-views.md#reference-fields) | [Reference fields](../../tests/test_reference_fields.py), [reassigned views](../../tests/test_moving_views.py) and [generated field loans](../../tests/test_field_arguments.py) check accepted and rejected cases. | Valid fixtures cover all four backends. At #371 only nongeneric records could hold references. [Shared fields in generic records](../reference/stored-views.md#reference-fields) now follow the same lifetime rules. |
| [Connection loop](../reference/server.md) (#362) | [Server tests](../../tests/test_server.py) cover grants, deadlines, stop signals, peer reuse and load with 1,000 simultaneous clients. The nightly case exercises 5,000. | Native Linux with a launcher grant. The Linux table allows 1,000,000 places. Host capacity requires a separate measurement. |
| [Persistent HTTP service](../../applications/http_service/README.md) (#370) | [Service tests](../../tests/test_http_service.py) cover pipelined requests, buffer pressure, slow readers and acknowledged changes surviving restart. | The persistent entry point runs on native Linux. A separate in-memory entry point serves two named clients on all four backends. |
| [Experimental HTTPS client](../reference/tls.md) (#371) | [TLS tests](../../tests/test_tls.py) use local peers to exercise certificate checks, deadlines, truncation and the example fetch. | Native Linux with system OpenSSL 3, a granted socket and explicit trust roots. |

## Evidence through #487

Measurements on [PR #487](https://github.com/CristianNichifor/crank-lang/pull/487)
at `74a919b64`. Each result applies to the named workload and host.

- [Editor replay](https://github.com/CristianNichifor/crank-lang/actions/runs/52666033352)
  with references first gave median opens of 2,672 ms for the formatter,
  1,942 ms for the build tool and 1,101 ms for KV. Median undo took 28,
  87 and 44 ms respectively. First navigation met 200 ms on all five
  samples for each of the first two projects and none for KV (median
  206.5 ms). The watch sample spent 29 ms in dependency scans, 22 ms
  identifying tools and 41 ms linking. These timings can overlap.
- [Sustained KV edits and reversals](https://github.com/CristianNichifor/crank-lang/actions/runs/52665967599)
  through C emission took 126.7 ms at the median on x64, with a range
  of 122.0–134.0 ms across 18 samples. Repeat across hosts given the
  157.8 ms median in the prior run. In the separate paired controls,
  all 36 edits and reversals on each host met 200 ms. The candidate
  met the 1% cold overhead goal in three of six x64 rounds and five of
  six ARM64 rounds. Both controls classified the result as unresolved.
- [Paired Direct Wasm trials](https://github.com/CristianNichifor/crank-lang/actions/runs/52665967514)
  against #486 gave intervals spanning parity for large log-summary,
  split-once and sort on both architectures. The separate comparison
  with Clang Wasm remains open.
- [Uneven work at four participants](https://github.com/CristianNichifor/crank-lang/actions/runs/52665967515)
  took 1.951 ms on x64 with grain capped at 128 and 2.486 ms with
  adaptive grain. ARM64 took 1.338 and 2.028 ms respectively. The
  expensive jobs were concentrated at the start of the input.
- [Two HTTP pairs](https://github.com/CristianNichifor/crank-lang/actions/runs/52665964712)
  tested both orders at 100,000 loopback connections with 1,024 paced
  readers. Single-service p99 was 902 and 307 µs. Four independent
  processes recorded 452 and 543 µs. The faster configuration changed
  with order. The driver used about one core. Shared-port throughput
  and saturation still need separate measurements.

## Evidence through #486

[PR #486](https://github.com/CristianNichifor/crank-lang/pull/486) merged
at `c6b901467` with 47 passing checks.

- [Formatter opening](https://github.com/CristianNichifor/crank-lang/actions/runs/52663283892)
  took 2,350 ms at the median on both revisions. In a separate instrumented
  replay, module checks took 2,184 ms of the first 2,377 ms and opening
  the imported file took 20 ms. Median undo was 25.7 ms on the formatter,
  76.8 ms on the build tool and 39.4 ms on KV.
- [KV controls](https://github.com/CristianNichifor/crank-lang/actions/runs/52663284026)
  met 200 ms on 36 of 36 x64 edits and reversals and 23 of 36 on ARM64.
  The sustained x64 median was 157.8 ms. Both cold comparisons remain
  unresolved at 1%. [Compiler instruction counts](https://github.com/CristianNichifor/crank-lang/actions/runs/52663283919)
  fell by 0.54% for small checks and 0.67% for application Wasm emission.
- [Uneven work](https://github.com/CristianNichifor/crank-lang/actions/runs/52663284168)
  at four participants took 2.26 ms with fixed grain 64 and 1.96 ms with
  adaptive grain on x64. ARM64 took 1.34 and 2.07 ms respectively.
  The adaptive size put the entire expensive prefix in one claim.
- The [earlier HTTP comparison](https://github.com/CristianNichifor/crank-lang/actions/runs/52660820016)
  at `df267620f` used 100,000 loopback connections. With 1,024 paced readers,
  p99 latency was 481 µs for one service and 466 µs for four independent
  processes. Each process recovered its own 13 items. The single service
  ran first, with one four-second window per configuration at that load.
  Repeat in both orders before drawing conclusions about scaling.

## Evidence through #484

[PR #484](https://github.com/CristianNichifor/crank-lang/pull/484) measured
the following changes against #483. The HTTP trial used an earlier revision
of the PR. These results apply to the named workloads and runners.

### Editor and compiler iteration

[Hosted editor replay](https://github.com/CristianNichifor/crank-lang/actions/runs/52653135484)
medians in milliseconds, with references requested first.

| Project | Open before | Open after | Undo before | Undo after |
| --- | ---: | ---: | ---: | ---: |
| Formatter | 1,493 | 1,502 | 86.5 | 17.8 |
| Build tool | 1,147 | 1,151 | 53.0 | 53.2 |
| KV | 671 | 668 | 66.3 | 27.7 |

All three met the 75 ms undo goal. None met 500 ms to open. After
navigation the server can defer collection for a likely full-buffer undo.
It still checks the replacement text and caps work between full collections.

[KV edit controls](https://github.com/CristianNichifor/crank-lang/actions/runs/52653135389)
met 200 ms on all 72 candidate edits and reversals across x64 and ARM64.
The separate sustained x64 run had a median of 146.5 ms over 18 edits
to `store.crk`, with a maximum of 223.4 ms. Repeat the 150 ms median
target across hosts. Both controls left the 1% cold overhead goal unresolved.

[Compiler instruction counts](https://github.com/CristianNichifor/crank-lang/actions/runs/52653135370)
for checking fell by 2.50% on small, 1.60% on imports and 0.61% on application.
C and Wasm emission counts changed by less than 0.11% in either direction.
In [paired guest timings](https://github.com/CristianNichifor/crank-lang/actions/runs/52653135372)
the large Direct Wasm sort ratio was 0.989 on ARM64 and 0.985 on x64.
The x64 interval included 1.0, as did both hosts' intervals for large
split-once and log-summary. These comparisons use the previous Direct
Wasm emitter as the baseline. The gap to Clang Wasm remains open.

### Task grain and HTTP progress

The [native task sweep](https://github.com/CristianNichifor/crank-lang/actions/runs/52653135347)
used four logical CPUs per Linux host. At 125,000 arithmetic rounds per
task, four participants took 28.1 ms against 75.7 ms with one on x64
(2.70×) and 19.0 ms against 66.7 ms on ARM64 (3.51×). The first sampled
four-participant win sustained through larger sizes was 4,096 rounds on
both hosts. This crossover depends on the work and machine.

With 65,536 one-round jobs in a shared batch, four participants using
the [experimental grain](../reference/work.md) took 2.04 ms on x64 and
1.22 ms on ARM64, within 2% of fixed grain 64. Sequential adaptive runs
took 0.85 and 1.06 ms respectively. The experiment leaves explicit
sizing and executor defaults unchanged.

The [Linux loopback trial](https://github.com/CristianNichifor/crank-lang/actions/runs/52650517614)
at `65daada06` verified all 100,000 connections before and after each of
24 four-second windows. Each cohort ran eight windows at a 50 ms cadence.

| Active readers | Replies inside 32 timed seconds | Median window p99 | Worst window p99 |
| ---: | ---: | ---: | ---: |
| 64 | 40,958 | 61 µs | 159 µs |
| 256 | 163,823 | 129 µs | 255 µs |
| 1,024 | 655,296 | 460 µs | 1,465 µs |

The largest cohort averaged 20,478 replies/s inside the windows. Another
29 replies arrived late and 35 scheduled ticks were skipped. Peak observed
server RSS was 36.5 MiB, excluding client and kernel memory. These paced
windows leave saturation throughput, physical network latency and
multicore scaling unmeasured.

## Evidence through #483

[PR #483](https://github.com/CristianNichifor/crank-lang/pull/483) merged
at `3866cfca3` with 48 passing checks.

- The [task sweep](https://github.com/CristianNichifor/crank-lang/actions/runs/52646246782)
  ran on four logical CPUs. At 125,000 arithmetic rounds per task, four
  participants achieved 3.16× the throughput of one on x64 and 3.51× on
  ARM64. Batching 64 one-round jobs per task sped up the four-participant
  run by 7.3× and 13.3× respectively. Sequential execution still won for
  those tiny jobs.
- The [paced HTTP trial](https://github.com/CristianNichifor/crank-lang/actions/runs/52644422110)
  used the earlier PR revision `e2bf02227`. With 100,000 loopback connections
  and a 50 ms interval, each of 1,024 readers received 79 or 80 verified
  replies in four seconds. The aggregate rate was 20,474.25 replies/s
  with 443 µs p99 latency. The client checked every connection before and
  after the window. This measures progress under a fixed load.
- [Editor medians](https://github.com/CristianNichifor/crank-lang/actions/runs/52646246632)
  for the formatter, build tool and KV were 1,575, 1,208 and 704 ms to open
  and 111, 57 and 80 ms to undo. All three exceeded the 500 ms opening goal.
  Only the build tool met the 75 ms undo goal.
- [KV controls](https://github.com/CristianNichifor/crank-lang/actions/runs/52646246689)
  met 200 ms on all 72 edits and reversals. The sustained x64 median
  was 166.9 ms against a 150 ms goal. Cold overhead within 1% remains open.

## Evidence through #482

[PR #481](https://github.com/CristianNichifor/crank-lang/pull/481) merged at
`85f3d672e` with 49 passing checks. [PR #482](https://github.com/CristianNichifor/crank-lang/pull/482)
merged at `bb14f467c` with 37 passing checks. The following measurements
apply to the workloads and hosts in those runs.

### Native task scaling

[Run one](https://github.com/CristianNichifor/crank-lang/actions/runs/52636388934)
and [run two](https://github.com/CristianNichifor/crank-lang/actions/runs/52637979411)
used different Linux runners, each with four available logical CPUs.
Each of 16 scopes joined eight tasks of 125,000 arithmetic rounds. The
[driver at #481](https://github.com/CristianNichifor/crank-lang/blob/85f3d672e/tools/bench/task_scaling.py)
verified the result against a separate calculation. Each row uses the
median of three timed processes after one warmup. Speedups compare
`task.parallel(host)` with one participant against the same executor with
more participants, counting the caller.

| Host | Sequential ms | One thread ms | Two threads | Four threads | Eight threads |
| --- | ---: | ---: | ---: | ---: | ---: |
| x64 Xeon 6975P-C | 65.29 | 66.36 | 1.96× | 3.18× | 3.02× |
| x64 Xeon Platinum 8573C | 86.16 | 87.37 | 1.97× | 3.28× | 3.16× |
| ARM64 part 0xd84 | 65.54 | 65.57 | 1.97× | 3.82× | 3.57× |
| ARM64 part 0xd49 | 65.74 | 66.20 | 1.94× | 3.50× | 3.39× |

Four threads were fastest on all four hosts. Eight participants shared
the same four CPUs. With just one round per task in 8,192 scopes, four
threads took 40–53 times as long as one. For small jobs, measure the
cost of batching multiple jobs per task. The static analysis could see
the loop but could not infer that its runtime bound would be one.

### Persistent HTTP connections

The [initial Linux run](https://github.com/CristianNichifor/crank-lang/actions/runs/52640805969)
verified 50,000 peers before the descriptor limit prevented the next
stage. The [isolated run](https://github.com/CristianNichifor/crank-lang/actions/runs/52641212235)
grew one loopback cohort through 25,000, 50,000 and 100,000 simultaneous
connections. At each stage every peer returned the expected GET result
before and after a four-second window. Twelve readers progressed every
second during that window, with 6,992 verified replies per window.
The remaining connections stayed idle between the two checks.

At 100,000 connections server RSS was 38,252,544 bytes (36.5 MiB),
excluding the load generator and kernel socket memory. Shutdown closed
99,999 idle sockets and finished one outstanding PUT. The restarted
service recovered 13 items. This checks occupancy and progress under
paced traffic. Sustained throughput with more active readers and
performance over a physical network require separate trials.

### Compiler iteration

The [compiler comparison](https://github.com/CristianNichifor/crank-lang/actions/runs/52637979162)
counted 3.87%, 2.48% and 0.82% fewer checking instructions on the small,
imports and application workloads respectively. [KV store edits](https://github.com/CristianNichifor/crank-lang/actions/runs/52637979137)
had a 155.7 ms median in the sustained run. The separate ARM64 control
met 200 ms on all 36 edits and reversals. The x64 control missed it on
both revisions with median edits of 212 ms on the base and 210 ms on
the candidate. Cold overhead within 1% remains unconfirmed.

## Evidence through #477

The following checks cover particular workflows on the named revisions.
The full qualification matrix above remains pinned to #290.

- [#475](https://github.com/CristianNichifor/crank-lang/pull/475) merged
  as `d66197cb4`. A [Linux HTTP replay on that merge](https://github.com/CristianNichifor/crank-lang/actions/runs/52603394448)
  kept 10,000 slots occupied over 32 four-second windows. Twelve readers
  progressed every second. The run verified 223,744 replies and 12,800
  replacements covering all 9,988 rotating slots, then 13 reads after restart.
  The [macOS server retry](https://github.com/CristianNichifor/crank-lang/actions/runs/52599998401/job/162775753120)
  and [earlier SQLite retry](https://github.com/CristianNichifor/crank-lang/actions/runs/52587051710/job/162774843084)
  passed once runners were available.
- [#476](https://github.com/CristianNichifor/crank-lang/pull/476) merged
  as `0024d1d8b`. [Compiler tests](https://github.com/CristianNichifor/crank-lang/actions/runs/52603585560)
  exercised Linux executable watch, ordinary shared builds with C and
  Python clients, failed links and deadlines on exclusive stdout pipes.
- [#477](https://github.com/CristianNichifor/crank-lang/pull/477) merged
  as `ba2a92909` with the tested tree of `40ff3d433`. All 45 PR checks
  passed, including [compiler correctness](https://github.com/CristianNichifor/crank-lang/actions/runs/52610668574),
  [Linux and macOS server behavior](https://github.com/CristianNichifor/crank-lang/actions/runs/52610668362),
  [Windows](https://github.com/CristianNichifor/crank-lang/actions/runs/52610668329)
  and [Windows ARM64](https://github.com/CristianNichifor/crank-lang/actions/runs/52610668517).
  Shared library watch, explicit C providers and positioned cache misses
  were tested on Linux. See [compiler measurements](../reports/python-compiler-priorities.md)
  for performance gaps. Later changes to sequential reads and manifest
  providers require their own checks.

## Host coverage through #460

The latest complete three-host comparison through #460 used the same
[merged #420 commit](https://github.com/CristianNichifor/crank-lang/commit/7ce8e8b4c881d0f684e87eb02435dd2fd8270738).
The runners used Python 3.14.0 and Node 24.11.1. The
[corpus driver](../../scripts/ci_platform_corpus.py) groups backends differently
on macOS and Windows, so the run counts differ for the same files.

| Host | Passing checks on #420 | Limits |
| --- | --- | --- |
| [Linux](https://github.com/CristianNichifor/crank-lang/actions/runs/52291503802) | All 27 compiler jobs across x86-64 and AArch64 | Nightly differential tests run separately. |
| [macOS arm64](https://github.com/CristianNichifor/crank-lang/actions/runs/52291494802) | Two unit shards and 636 corpus runs with Clang 23.1.7 | 627 unit skips |
| [Windows x64](https://github.com/CristianNichifor/crank-lang/actions/runs/52291499428) | Four unit shards and 1,272 corpus runs with Clang 20.1.8 | 910 unit skips |

The [29 December macOS schedule](https://github.com/CristianNichifor/crank-lang/actions/runs/52493510814)
ran on #443 (`54d209a7b`). Shard 1 passed. Shard 0 never acquired a runner.
On that same commit, five [nightly differential jobs](https://github.com/CristianNichifor/crank-lang/actions/runs/52491338261)
failed. Tasks, views and records reported unexpected diagnostics, destruction
reported Direct Wasm traps and ownership reported output ordering differences.
The passing PR checks below do not establish that these cases have been fixed.

The PR head and merged commit had identical Git trees for each of the
following revisions. Both passed Linux compiler checks, focused Windows x64
checks and a Windows ARM64 native teams probe.

| Revision | PR checks | Host evidence |
| --- | ---: | --- |
| [#459](https://github.com/CristianNichifor/crank-lang/pull/459) (`5902e2044`) | 50/50 | [Linux](https://github.com/CristianNichifor/crank-lang/actions/runs/52490620084), [Windows x64](https://github.com/CristianNichifor/crank-lang/actions/runs/52490620141), [Windows ARM64](https://github.com/CristianNichifor/crank-lang/actions/runs/52490620085), [Linux and macOS server contract](https://github.com/CristianNichifor/crank-lang/actions/runs/52490620186) and [Windows x64 SQLite applications and SDK probe](https://github.com/CristianNichifor/crank-lang/actions/runs/52490620010) |
| [#460](https://github.com/CristianNichifor/crank-lang/pull/460) (`b8a9425d9`) | 46/46 | [Linux](https://github.com/CristianNichifor/crank-lang/actions/runs/52497142245), [Windows x64](https://github.com/CristianNichifor/crank-lang/actions/runs/52497142177) and [Windows ARM64](https://github.com/CristianNichifor/crank-lang/actions/runs/52497142187). No macOS PR job ran. |

The [scheduled Windows suite](https://github.com/CristianNichifor/crank-lang/actions/runs/52496673145)
used #459. The corpus and three unit shards passed. The hosted runner for
[unit shard 1](https://github.com/CristianNichifor/crank-lang/actions/runs/52496673145/job/162407950564)
lost contact before publishing its report. Neither #459 nor #460 has a
complete three-host comparison.

## Evidence through #458

Each result applies to its linked revision and workload. The full qualification
above remains specific to #290.

- **Borrowing.** [Shared fields in generic records](../reference/stored-views.md#reference-fields)
  let a [map iterator](../reference/map.md#iteration) lend a key and value together
  (#442). The [#456 ordered map fixture](../../tests/pass/map-ordered.crk) returns
  a pair or key through an immutable local iterator and mutates the map after
  the last use of the loan.
- **Linux connections.** The [first](https://github.com/CristianNichifor/crank-lang/actions/runs/52383985519)
  and [second](https://github.com/CristianNichifor/crank-lang/actions/runs/52384705068)
  loopback trials checked one million replies before and after a 60-second idle hold.
  The [turnover run](https://github.com/CristianNichifor/crank-lang/actions/runs/52397469571)
  replaced 10,000 clients three times and checked every reply after each refill.
  These echo trials leave sustained HTTP throughput and fairness at that scale open.
- **Compiler.** In [#457](https://github.com/CristianNichifor/crank-lang/actions/runs/52473448963),
  paired KV store edits through hosted C went from 142 to 138 ms. A separate
  sustained run measured a median of 221.6 ms across 18 edits and reversals,
  above the 200 ms target. Cold time fell 3.4% on KV but rose 5.4% on
  `edit-reuse`, above the 1% overhead target.
- **KV startup.** [#458](https://github.com/CristianNichifor/crank-lang/actions/runs/52476915267)
  sized the [scan window](../../applications/kv/README.md) from the open log.
  Small native KV ran faster in all 20 pairs on one x64 host. Process medians
  fell from 1.956 to 1.395 ms. Three separate pairs showed median minor faults
  falling from 449 to 163 and peak RSS from 3,196 to 2,160 KiB. Medium and large
  timing ratios were 0.992 (0.990–1.000) and 0.985 (0.913–1.015).

In the [#457 editor replay](https://github.com/CristianNichifor/crank-lang/actions/runs/52473448962),
each fresh session opened the entry and an import, made a semantic edit, then
requested a definition followed by references. Answers matched fresh analysis.
Each cell shows one base and one candidate observation in milliseconds.
Opening took longer on all three projects.

| Project | Open | First definition | First references |
| --- | ---: | ---: | ---: |
| Formatter | 1,506 → 1,662 | 260 → 143 | 718 → 284 |
| Build tool | 1,258 → 1,348 | 214 → 212 | 577 → 405 |
| KV | 678 → 707 | 114 → 84 | 426 → 341 |

## CI coverage for #452 and #453

[#452](https://github.com/CristianNichifor/crank-lang/pull/452) passed 44 of 45 checks.
The Linux and macOS server tests passed. GitHub cancelled the optional
[macOS SQLite job](https://github.com/CristianNichifor/crank-lang/actions/runs/52450062832/job/162253712389)
after 17 min 50 s without a runner. SQLite on macOS remains unverified for
that revision. [#453](https://github.com/CristianNichifor/crank-lang/pull/453)
passed all 49 checks. Windows and macOS PR coverage was focused. The
[full host runs for #398](#ci-coverage-for-398) cover an earlier tree.

In the [#453 editor replay](https://github.com/CristianNichifor/crank-lang/actions/runs/52454493960),
diagnostics and navigation matched fresh analysis. Each cell is one observation
in milliseconds. Navigation combines definition and references after the edit.

| Project | First semantic edit on base | First semantic edit on #453 | Navigation on #453 |
| --- | ---: | ---: | ---: |
| Formatter | 1,601 | 136 | 958 |
| Build tool | 1,130 | 143 | 861 |
| KV | 599 | 83 | 571 |

The [separate compiler run](https://github.com/CristianNichifor/crank-lang/actions/runs/52454493998)
measured 18 KV edits and reversals through hosted C at 214.9–226.2 ms.
The median of 218.4 ms exceeded 200 ms. Paired cold overhead reached 1.64%
against a 1% review target. Peak retained Python allocations stayed within
the 20 MB target at 17.18 MB. These measurements guide review independently
of CI pass counts.

## CI coverage for #450 and #451

[#450](https://github.com/CristianNichifor/crank-lang/pull/450) passed 49 checks.
The [competitor run](https://github.com/CristianNichifor/crank-lang/actions/runs/52440520360)
verified 351 timings. On Xeon 6975P-C the [paired trials](https://github.com/CristianNichifor/crank-lang/actions/runs/52440520321)
measured a median candidate/base ratio of 0.896 for large Direct Wasm
log-summary. Its guest median was still 82.7 ms against 68.7 ms for Clang Wasm.

[#451](https://github.com/CristianNichifor/crank-lang/pull/451) passed 39 checks.
The [private edit comparison](https://github.com/CristianNichifor/crank-lang/actions/runs/52443727289)
reported zero correctness or coverage failures. Across 18 KV edits and
reversals through hosted C, elapsed times ranged from 159.4 to 174.8 ms.
A separate replay measured 17.18 MB peak retained Python allocations.
The [editor replay](https://github.com/CristianNichifor/crank-lang/actions/runs/52443727316)
matched fresh analysis, but first semantic edits before navigation took
1,806 ms in the formatter, 1,331 ms in the build tool and 714 ms in KV.

The [Linux and macOS pipe probes](https://github.com/CristianNichifor/crank-lang/actions/runs/52443727342)
exercise private cancellation and wake handling. The
[file I/O contract](../design/threads-and-task-io.md) still allows a blocked
regular file operation to finish after its deadline.

## CI coverage for #449

All 50 checks passed on [#449](https://github.com/CristianNichifor/crank-lang/pull/449).
The PR head `067131841`, GitHub’s test merge `55f24f91b` and the
[merge on dev](https://github.com/CristianNichifor/crank-lang/commit/b717dedc9ef3146c1d2c86a7f3448c72d94b542d)
share Git tree `57e9bd634`. Windows and macOS ran focused checks.
The [full host runs for #398](#ci-coverage-for-398) cover an earlier tree.

| Host | Verified scope |
| --- | --- |
| [Linux x86-64 and AArch64](https://github.com/CristianNichifor/crank-lang/actions/runs/52435346048) | Units, pass corpus and Wasmtime on both architectures, plus kernel checks on x86-64. The tool jobs recorded Python 3.14.0, Node 24.11.1, Clang 22.1.8 and Wasmtime 51.0.0 bindings. |
| [Windows x86-64](https://github.com/CristianNichifor/crank-lang/actions/runs/52435346006) | Wasm C exports and focused PR checks with Python 3.14.0, Node 24.11.1 and Clang 20.1.8. The test runner reported 416 passes and 69 skips. A separate [SDK job](https://github.com/CristianNichifor/crank-lang/actions/runs/52435346017) ran the SQLite probe, store and documentation index. |
| [Windows ARM64](https://github.com/CristianNichifor/crank-lang/actions/runs/52435346052) | Native scoped worker probe only. |
| [macOS ARM64](https://github.com/CristianNichifor/crank-lang/actions/runs/52435346042) | The SQLite store and documentation index ran with Apple Clang 21.0.0. The [server job](https://github.com/CristianNichifor/crank-lang/actions/runs/52435347404) checked the shared contract, Darwin queue and descriptor behavior, and repeated HTTP progress and shutdown on loopback. It establishes no connection capacity. |

The [Linux x86-64 unit logs](https://github.com/CristianNichifor/crank-lang/actions/runs/52435346048/artifacts/18109631029)
record both [relocated tool tests](../../tests/test_local_install.py) passing.
Shard 23 built the workspace outside the checkout, rebuilt after a same-size
import edit and restored the original. Shard 41 checked the moved installation.

The [competitor run](https://github.com/CristianNichifor/crank-lang/actions/runs/52435346009)
verified 351 timings across 13 workloads and three sizes on shared Linux
x86-64 runners. Seven languages ran natively. Direct and Clang Wasm covered
Crank only. Compare timings within each host and measurement mode.

## CI coverage for #398

All three manual workflows tested [the merged commit](https://github.com/CristianNichifor/crank-lang/commit/beddc971d23b7ed02f348faf6ff2c4dfe2c5d99c)
on `dev`. The [host verifier](../../scripts/ci_host_evidence.py) checked
the job lists, artifact digests and test reports. The Linux receipts also
matched the checked-out sources and independently discovered test inventory.
The runners used Python 3.14.0 and Node 24.11.1.

| Workflow | Scope | Clang |
| --- | --- | --- |
| [Linux](https://github.com/CristianNichifor/crank-lang/actions/runs/52155529447) | All 27 jobs passed, including 17 test phases across x86-64 and AArch64. | 22.1.8 on x86-64 |
| [Windows](https://github.com/CristianNichifor/crank-lang/actions/runs/52155526355) | Four unit shards passed with 879 skips. All 1,268 corpus runs passed. | 20.1.8 |
| [macOS](https://github.com/CristianNichifor/crank-lang/actions/runs/52155523449) | Both unit shards passed with 636 skips. All 634 corpus runs passed. | 23.1.7 |

This record covers #398 only. The Windows ARM64 probe runs separately.
The macOS jobs predate the [S3 server trial](../design/macos-server-decision.md)
and provide no evidence for its behavior or capacity.

## CI coverage for #388

[#388](https://github.com/CristianNichifor/crank-lang/pull/388) merged as
`a18a3f989`. The pull request head `e62f17e2e` and the merge have the same
Git tree (`36b794e341199cefacd8cdd5d5795a43ef877517`).

| Check | Result and scope |
| --- | --- |
| [Linux compiler correctness](https://github.com/CristianNichifor/crank-lang/actions/runs/52128757960) | Units, pass corpus and Wasmtime passed on x86-64 and AArch64. Kernel checks passed on x86-64. The x86-64 runner used Python 3.14.0, Node 24.11.1, LLVM 22.1.8 and Wasmtime 51.0.0. |
| [Windows x86-64 PR checks](https://github.com/CristianNichifor/crank-lang/actions/runs/52128757822) | The focused suite reported 272 passed and 19 skipped. The job also checked changed pass fixtures and Wasm C exports with Clang 20.1.8 and Wasmtime 51.0.0 bindings. |
| [Windows x86-64 full run](https://github.com/CristianNichifor/crank-lang/actions/runs/52130863596) | All four unit shards passed with 877 skipped cases in the JUnit reports. The Node directory adapter passed. All 1,268 corpus runs passed. Tools included Python 3.14.0, Node 24.11.1, Clang 20.1.8 and Wasmtime 51.0.0 bindings. |
| [Windows ARM64](https://github.com/CristianNichifor/crank-lang/actions/runs/52128757823) | The scoped worker probe passed with Clang 22.1.8. Coverage is limited to drain, cancellation and retirement after partial startup. |
| [macOS shard 0](https://github.com/CristianNichifor/crank-lang/actions/runs/52130860702/job/161197149805) | 3,428 unit tests passed and 247 were skipped. All 318 corpus runs passed with Python 3.14.0, Node 24.11.1 and Homebrew Clang 23.1.7. |
| [macOS shard 1](https://github.com/CristianNichifor/crank-lang/actions/runs/52130860702/job/161214554610) | 3,607 unit tests passed and 387 were skipped. All 316 corpus runs passed with the same tool versions as shard 0. GitHub cancelled the [first attempt](https://github.com/CristianNichifor/crank-lang/actions/runs/52130860702/job/161197149304) before assigning a runner. The retry used the same commit. |

The [Linux x86-64 unit job](https://github.com/CristianNichifor/crank-lang/actions/runs/52128757960/job/161190725343)
recorded both relocated-install tests as passing in
[its unit log](https://github.com/CristianNichifor/crank-lang/actions/runs/52128757960/artifacts/17983953931)
while the artifact is retained. The [workspace test](../../tests/test_local_install.py)
runs the moved launcher from `PATH` outside the checkout with `PYTHONPATH`
unset. It builds and runs two native members, changes an imported file
without changing its length and restores the original file. The first
executable prints 1, 3 and 1 across those builds. The second prints 2 each time.

The [Windows shard 1 report](https://github.com/CristianNichifor/crank-lang/actions/runs/52130863596/artifacts/17985213113)
and [macOS shard 1 report](https://github.com/CristianNichifor/crank-lang/actions/runs/52130860702/artifacts/17987822380)
also record both relocated-install tests passing. Windows invokes the moved
launcher with Python. The [exclusion inventory](../design/full-language.md#ci-tree-check)
and the host limits below still apply. The native connection loop remains
Linux-only.

## CI coverage for #372

[#372](https://github.com/CristianNichifor/crank-lang/pull/372) merged as
`43212c891`, with the same Git tree as tested commit `a9ec41c61`
(`316a7af63ba069fc4c9272389782d013293038ae`).

| Check | Result and scope |
| --- | --- |
| [Linux compiler correctness](https://github.com/CristianNichifor/crank-lang/actions/runs/52020291248) | Passed units, the pass corpus and Wasmtime phases on x86-64 and AArch64, plus the x86-64 kernel checks. Tools included Python 3.14.0, Node 24.11.1, LLVM 22 and Wasmtime 51.0.0. |
| [Windows x86-64](https://github.com/CristianNichifor/crank-lang/actions/runs/52020291122) | Passed focused PR tests, changed pass fixtures and Wasm C exports with Python 3.14.0, Node 24.11.1, LLVM 20.1.8 and Wasmtime 51.0.0 bindings. The full units and corpus steps and the Node worker directory-grant step were skipped. |
| [Windows ARM64](https://github.com/CristianNichifor/crank-lang/actions/runs/52020291166) | Passed the native Windows SDK scoped worker probe with Clang 22.1.8. Coverage is limited to drain, cancellation and retirement after partial startup. |
| [macOS](https://github.com/CristianNichifor/crank-lang/actions/runs/52020285328) | Both units and corpus shards passed with Python 3.14.0, Node 24.11.1 and Homebrew Clang 23.1.7. [Shard 0](https://github.com/CristianNichifor/crank-lang/actions/runs/52020285328/job/160842818019) passed on the first attempt. After a runner capacity cancellation, [shard 1](https://github.com/CristianNichifor/crank-lang/actions/runs/52020285328/job/160857519799) passed on attempt two. |
| Linux x86-64 benchmarks | [Cachegrind instruction counts and paired timing](https://github.com/CristianNichifor/crank-lang/actions/runs/52020291177) and [changed-path checks and compiler throughput](https://github.com/CristianNichifor/crank-lang/actions/runs/52020291169) passed. Paired timing reports direction only. |
| Local merged-tree verification | The relocated install test below and `./crank test docs --docs` passed on Linux x86-64 (118/118 documentation examples), with Python 3.14.0, Node 24.11.1 and Clang 22.1.8. |

Platform jobs apply the [exclusion inventory](../design/full-language.md#ci-tree-check).
The macOS shard reports record their skips. The feature-specific host limits
are listed below.

## Application and compiler checks in #372

These checks can be repeated independently with the tools in the
[CI guide](../guides/ci.md).

| Area | How to repeat the checks | Scope |
| --- | --- | --- |
| Cross-feature language cases | `python3 tools/checks/feature_programs.py --family reassigned-views --seeds 0:3` | Also run `trait-collisions` and `unread-errors`. Each seed has an expected output and an expected diagnostic for one edit. |
| Incremental compiler | `python3 -m unittest tests.test_module_c tests.test_build_watch` | Compares fresh results with edit sequences and checks failed publication and recovery. [Build on every save](../guides/compiler-guide.md#build-on-every-save) describes the Linux opt-in and report differences. |
| SQLite | `python3 -m unittest tests.test_sqlite_store tests.test_doc_site_index` | Use Linux with SQLite development files, macOS with the SDK stub or a Windows x64 developer shell with the [SDK import library](../../libraries/sqlite/README.md). The [index](../../applications/doc_site/README.md#persistent-page-index) is optional. |
| Bounded reads | `./crank test tests/pass/io-chunks.crk --backend all` | Portable callbacks. Use [gzip](../../tests/test_gzip_tool.py) and [HTTPS](../../tests/test_tls.py) for real consumers. |
| HTTP | `python3 -m unittest tests.test_server tests.test_http_service` | Shared host contract and Linux runtime tests. The scheduled job adds 5,000 idle peers. See [measurements](../design/large-servers-design.md). |
| Editor | `python3 -m unittest tests.test_lsp_server.ProjectRecoveryTests` | Replays incomplete edits in the formatter, build tool and KV store. |
| Relocated tools | `python3 -m unittest tests.test_local_install.LocalInstallTests.test_relocated_install` | Installs the current commit outside the checkout, then rebuilds a same-size edit and its reversal. |

## Feature coverage on 2026-12-21

[#258](https://github.com/CristianNichifor/crank-lang/pull/258) merged as
`038f953a`. [#259](https://github.com/CristianNichifor/crank-lang/pull/259)
merged as `af514bef` after 34 checks passed. [#260](https://github.com/CristianNichifor/crank-lang/pull/260) and
[#261](https://github.com/CristianNichifor/crank-lang/pull/261) merged as
`679d3855` and `5ce5d339`. Both passed 34 checks.
[#262](https://github.com/CristianNichifor/crank-lang/pull/262) merged as
`e23101f5` after 34 checks passed. [#263](https://github.com/CristianNichifor/crank-lang/pull/263)
merged as `5f53196e` and [#264](https://github.com/CristianNichifor/crank-lang/pull/264)
merged as `208c51d7`. Each passed 35 checks.
[#265](https://github.com/CristianNichifor/crank-lang/pull/265) merged as
`54d657bc`, including experimental Direct Wasm compute workers.
[#266](https://github.com/CristianNichifor/crank-lang/pull/266) and
[#267](https://github.com/CristianNichifor/crank-lang/pull/267) merged as
`46813bf7` and `04df6091`. See the [F22–F25 review](completeness.md#scope-of-the-review)
for the scope of each criterion.

| Capability | Merged through #258 | Added in #259 | Limit at #259 |
| --- | --- | --- | --- |
| [File tasks](../reference/function-effects.md) | Guarded pairs and separate single-read deadlines | Groups of two to eight independent reads | Opt-in on hosted Linux and macOS native builds. Writes stay sequential. |
| [Channels](../reference/sync.md) | Integer and boolean messages | Four-field `sync.Record` messages | One sender and one receiver. Each field must be an integer or boolean. |
| [TCP](../reference/net.md) | A preconnected stream and exact transfers with progress counters | POSIX guest requests for one dial or accept | Exact launcher grants also cover ordered guest requests on both Node worker runners. No DNS or reusable listener. |
| [Process capture](../reference/process.md) | Per-stream retention limits | Direct-child wait budget with `run_timeout` | Descendants may survive. The wait budget excludes setup and cleanup. Temporary files can grow without bound in #259. |
| [Traits](../reference/borrowed-dispatch.md) | Shared and exclusive borrowed dispatch, scalar argument expressions | [Field-derived ordering](../../tests/pass/traits-derived-order.crk) for concrete records and enums | `Ordered` requires `Equal`. Exclusive results require one caller-owned lender. Records holding exclusive fields stay local. |
| [Borrowing](../reference/stored-views.md) | Checked disjoint subslices | More disjoint ranges using checked arithmetic on immutable bounds | Every conflicting pair needs a proof. Runtime arithmetic and slice checks remain. |
| [Wasm workers](../reference/wasm-workers.md) | Up to eight Clang Wasm workers plus the caller, shared atomics and plain record messages | [Direct Wasm pool](../../tools/checks/wasm_thread_probe/direct-pool.md) (private in #259) for eligible compute groups | Ordinary Direct Wasm builds remain sequential. Both runners accept explicitly granted I/O groups. |
| [Direct Wasm DWARF](../../HOST-ABI.md#debug-data) | Scalar parameters and fields of shared flat records | Nested record layouts, frame records and selected stable aliases | Local views and aliases into resizable buffers can be omitted. |
| [SIMD](../reference/simd-int.md) | Default lowering on hosted native x86-64 and AArch64 and hosted core Direct Wasm | Native arithmetic checks and a [Wasm instruction price audit](../../tools/profiling/simd_pricing_probe/pricing.md) | `--scalar` selects portable lowering. |

## Other changes in #259

- [JSON Lines](../reference/json-children.md#reading-json-lines-in-bounded-space)
  uses caller-provided storage for one line. [Decimal parsing](../reference/error-context.md)
  can report the byte offset of a bad field without changing the error type.
- The [ownership tests](../../tests/test_owner_transfer_model.py) compare
  destruction order and allocation failures across backends. The interpreter
  now orders temporary allocations and cleanup hooks together.
- An [internal WASI adapter](../../tests/test_wasi_preopen_streams.py) supplies
  file streams from explicit directory grants to a held filter. The Crank
  transform receives no filesystem authority.
- `crank fuzz` accepts per-seed step budgets and bounded reduction attempts.
  [Build facts](../../tests/test_build_facts.py) identify the compiler sources
  and the lock bytes consulted during a build.
- [Filesystem tests](../../tests/test_fs_failures.py) exercise failed opens,
  interrupted metadata queries and short writes across host adapters.
- The [Linux x64 and arm64](https://github.com/CristianNichifor/crank-lang/actions/runs/50596091459)
  and [Windows](https://github.com/CristianNichifor/crank-lang/actions/runs/50596091432)
  workflows passed at `bbb8c6fe`. macOS needs a host run at the same revision.
  Cross-compilation cannot establish platform parity.

## Candidate #273 release evidence

[PR #273](https://github.com/CristianNichifor/crank-lang/pull/273) merged as
`bbc82361`. Its Git tree `94e3eebc68eca8ccdc246b5d6a627b9f85340423` matches
nightly `c022f3a1`. All 31 PR checks passed. The supplemental
[Windows](https://github.com/CristianNichifor/crank-lang/actions/runs/50890333747)
and [macOS](https://github.com/CristianNichifor/crank-lang/actions/runs/50890339319)
runs passed all seven jobs. The release checker matched the six PR workflow
checkout trees and verified the platform reports. These results cover that
tree only. Subsequent worker and compiler changes require a fresh matrix.

## Candidate #271 release evidence

[PR #271](https://github.com/CristianNichifor/crank-lang/pull/271) at
`4765cfa2` and nightly `7456351a` share Git tree
`615d41f26c7397b6539ef3140d17bd0992ffcdee`. The
[focused Windows suite](https://github.com/CristianNichifor/crank-lang/actions/runs/50859347479)
passed after correcting path and byte-offset expectations, observing the
Windows pipe readiness signal and rechecking the monotonic deadline before
terminating a blocked guest. The
[Windows ARM64 probe](https://github.com/CristianNichifor/crank-lang/actions/runs/50859347539)
covers the C-host team SDK only.

Use the [Linux checks](https://github.com/CristianNichifor/crank-lang/actions/runs/50859347562),
[changed-path measurements](https://github.com/CristianNichifor/crank-lang/actions/runs/50859347523)
and full [Windows](https://github.com/CristianNichifor/crank-lang/actions/runs/50859331772)
and [macOS](https://github.com/CristianNichifor/crank-lang/actions/runs/50859337784)
runs for this tree. Each new release tree needs its own
[evidence review](../design/full-language.md#ci-tree-check), including skipped
tests and the exclusions below.

### F23 scoped team evidence

- The [team fixture](../../tests/fixtures/work-team.crk) exercised
  cancellation, drain and reuse across two submissions. The
  [ordered-result fixture](../../tests/pass/work-team-results.crk) exercised
  typed failure selection by input order and verified that invalid batch
  sizes leave slots untouched. Both passed on the interpreter, native,
  Clang Wasm and Direct Wasm in ordinary test mode.
- The [native pool test](../../tests/test_work_batch.py) observes a worker
  participating in both submissions, checks for a drained queue, and injects
  startup refusal to verify caller execution. The [Node lifecycle test](../../tests/test_wasm_workers_cli.py)
  observes a real worker thread on both emitters, clean exit after reuse and
  retirement after a second-batch trap. It denies shared memory in a Node
  preload and verifies refusal before worker creation.
- [Unused-team controls](../../tests/test_work_batch.py) compare a plain
  program, an import-only program and a program with an unreachable team.
  They check zero native startup and guest heap calls, and equal Wasm
  core sections with zero imports and zero memory-growth instructions.
  Custom Wasm sections are outside the comparison.

### Operation and platform exclusions

| Operation | Supported path and evidence boundary |
| --- | --- |
| Scoped team execution | Native builds with the thread option and the two opt-in Node worker runners can use workers. Interpreter and ordinary Wasm use sequential task execution. Browser and WASI hosts have no worker interface for these runners. Shared-memory refusal is tested in Node. The Windows ARM64 job covers only the C-host team SDK probe. It does not execute the language-facing team fixture, either Node runner, the ordered result tests, or other ARM64 platform suites. |
| Independent TCP grant suspension | Eligible single reads, writes and exact transfers can release native execution slots on Linux, macOS and Windows. All nine grant tests passed on [macOS at `69a976c9`](https://github.com/CristianNichifor/crank-lang/actions/runs/50870688832/job/157016440630) and [Windows x64 at `05e2e063`](https://github.com/CristianNichifor/crank-lang/actions/runs/50873629438/job/157026693277). These runs establish operation coverage on the named revisions. The release gate still requires one common tree. General blocking calls and Wasm tasks cannot use this scheduler. The [grant suite](../../tests/test_net_grants.py) exercises ready siblings, cancellation and full-output backpressure. Windows ARM64 IOCP is outside the team probe. |
| Held directory grants and writes in Node workers | Linux uses descriptor-relative traversal. macOS and Windows require their platform's [trusted Node addon](../../HOST-ABI.md#node-directory-support-on-macos-and-windows) for held directory operations. Directory mutations run on the caller. Windows directory sync returns `SyncUnsupported`. The Windows x64 full run builds the addon for a targeted suite. The [grant tests](../../tests/test_worker_grant_parity.py) enable the Linux and Windows-addon write and traversal cases, but those specific cases skip macOS. Obtain equivalent macOS live evidence before crediting those operations. |
| Cancellable file and stream I/O in Node workers | Live stream waits require supported pipe handles. Windows input requires an exclusive reader and output needs a byte pipe whose mode can be restored. An in-progress synchronous file call can outlast its deadline. The [file deadline tests](../../tests/test_wasm_worker_io_cancel.py) require expiry, cancellation and retry on both Windows worker engines. A retry must observe the original cursor position. Confirm the results on the candidate Windows runner. |
| TCP in Node worker programs | Both emitters support one preconnected session, one exact guest dial or accept, or an ordered batch of two to eight endpoints. [Guest request tests](../../tests/test_wasm_net.py) run both directions. Setup and batch operations stay on the caller. The [independent socket suite](../../tests/test_wasm_grant_slots.py) covers two stalled reads beside a write on a third connection. Direct suspending transfers can share two lanes across three sockets. The same rounds accept regular and positioned reads from granted files. A synchronous read may outlast a socket deadline. The Windows handoff test shares a live TCP connection with the child process and checks the partial transfer, cancellation, resumption and close. Confirm both engine results on the Windows runner. The [network suite](../../tests/test_wasm_worker_network.py) exercises a stalled transfer beside a file read, cancellation and resumption. The duplicate-instance test uses inherited descriptors on POSIX and private pipes on Windows. The ARM64 SDK probe provides no evidence for Windows Node networking. |
| WASI ordered TCP batches | Both Wasm emitters support batches through the Wasmtime Preview 1 socket runner. The [batch tests](../../tests/test_wasi_tcp_batch.py) exercise ordered setup, grant exhaustion, deadlines and cleanup after a trap. They require Python Wasmtime. The standard macOS and Windows unit dependency list does not install it. The local Linux run executed all four batch tests. Credit the Linux unit shards once their reports show these cases ran. |

The local I/O audit ran 30 tests across the grant, cancellation, worker
network and WASI batch suites. Twenty-eight passed. Linux skipped the two
Windows-only directory tests.

F23 remained open at that snapshot. The [#290 review](qualification-290.md)
records the later same-tree results and the remaining host limitations.

## After #267

This section keeps the notes of the batches #263 to #271. For the state since #290 see
[what works, and its limits](capabilities.md#since-290).

[Merged #269](https://github.com/CristianNichifor/crank-lang/pull/269)
adds [scoped team reuse](../reference/work.md#reusing-a-scoped-team),
[preconnected worker TCP](../reference/wasm-workers.md#preconnected-tcp-for-node-workers)
and opt-in Windows directory grants. [Merged #270](https://github.com/CristianNichifor/crank-lang/pull/270)
adds ordered team results and suspension of eligible direct exact transfers
on independently granted native sockets on Linux and Windows.

[Merged #268](https://github.com/CristianNichifor/crank-lang/pull/268)
adds Windows worker file reads, TCP half cancellation, WASI request ordering,
shared slice results in borrowed dispatch, inline debugger frames and native
four-lane floating-point extrema. The following history covers merged work.

Since #262, the [Windows ARM64 runtime probe](https://github.com/CristianNichifor/crank-lang/actions/runs/50762239513)
has exercised scoped teams on a native runner. #264 extends the POSIX scheduler to Windows,
adds guest requests to the WASI adapter and validates more slice proofs.
#266 adds Linux and macOS Clang worker file reads, deadline-aware TCP,
mixed native scheduling and Windows native directory support.

### Concurrency in #267

The merged tree at `04df6091` supports these operations.

- Both [Wasm worker backends](../reference/wasm-workers.md) support complete
  groups of granted regular-file reads, positioned reads, writes, syncs and
  metadata queries on Linux and macOS. The host checks file identities at
  dispatch. Directory listing and mutations run on the caller. Writable
  files are opened under a writable directory grant.
- A supported inherited stream can run with independent file or compute
  tasks. [Cancellable operations](../reference/wasm-workers.md#cancellable-file-and-stream-operations)
  support live monotonic deadlines on supported Linux and macOS pipes and
  inherited Windows byte pipes. A synchronous regular-file call can
  outlast a deadline.
- Native `--parallel-io` can overlap a split TCP read and write with
  independent file I/O and compute on Linux, macOS and Windows. A failed
  admission check keeps the group on the caller in source order. The
  application must allow that order or provide bounded waits.

The [worker CLI tests](../../tests/test_wasm_workers_cli.py) check directory
listing and metadata submissions on both backends. The
[worker grant tests](../../tests/test_worker_grant_parity.py) cover simultaneous
writes and grant confinement. [Cancellation tests](../../tests/test_wasm_worker_io_cancel.py)
exercise expired operations and supported pipes. The
[native duplex test](../../tests/test_connected_stream.py) checks that a
send and file write finish while receive stalls. See the [Linux](https://github.com/CristianNichifor/crank-lang/actions/runs/50817933808),
[Windows](https://github.com/CristianNichifor/crank-lang/actions/runs/50817920300)
and [macOS](https://github.com/CristianNichifor/crank-lang/actions/runs/50817926182)
run reports for the tested subsets.

### Other changes

- [Guard validation](../../crank_lang/ir/guard_validation.py) checks normalized
  comparisons and literal offsets against the original typed expressions.
  The validator also checks fixed-array bounds, `usize +=` overflow,
  slice element indices, minimum lengths and native range endpoints
  against live facts. It relies on accurate binding identities and on
  earlier analysis to invalidate facts after mutation.
  [Fault injection tests](../../tests/test_guard_validation.py) verify that
  rejected proposals leave the runtime checks in place. Other analyses still
  have their own proof rules.
- [Function values](../../tests/test_function_record_abi.py) can receive and
  return nonempty plain records with public scalar fields. Borrowed trait
  methods can also receive nested plain records.
- [Diagnostic explanations](../reference/diagnostic-explanations.md) and
  [source-shape comparisons](../../tools/checks/rule_inventory/README.md)
  distinguish program rejection from checks kept in valid code.

### Language and libraries

- [Generic records and enums](../reference/generic-data-contract.md) can
  require traits on their type parameters. They can derive `Equal`,
  [ordering](../../tests/pass/traits-derived-generic-order.crk) and
  [hashing](../reference/derived-hash.md) when their fields meet the trait
  requirements. Generic `==` keeps its structural semantics.
- [Derived descriptions](../reference/derived-describe.md) write records,
  generic records and concrete enums to caller scratch. A named nongeneric
  record or enum can refer to an [associated type](../reference/iteration.md)
  when exactly one visible trait supplies a direct binding.
- [Borrowed methods](../reference/borrowed-dispatch.md) can use inherited
  defaults, nested typed error results and nested record arguments with public
  scalar leaves. Methods can return nested plain records independent of the receiver.
  Shared views can return a [reference or slice](../../tests/pass/dyn-loan.crk)
  of scalar elements borrowed from the receiver. An exclusive view may
  return from a function borrowing one mutable caller parameter. The
  `--borrowed-dispatch` build option also supports nested record arguments,
  plain record results, and checked shared reference results.
- [Returned records](../reference/stored-views.md) can borrow from multiple
  mutable slice parameters when the checker proves disjointness.
- [Block channels](../reference/sync.md#fixed-width-blocks) copy a fixed
  number of integers, floats or booleans per message. Scalar, record and block rings
  support one to eight senders and one to eight receivers.
  A contended operation returns `Busy`. [Ordered map removal](../reference/map.md#removal) preserves
  iteration order. [UTF-8 validation](../reference/utf8.md#validate-a-stream-and-count-scalar-values) tracks byte
  offsets across chunk boundaries.
- [Configuration diagnostics](../../examples/config-location.crk) report
  a zero-based byte offset and one-based line and byte column in caller
  storage. [Regex replacement](../reference/regex.md) can limit substitutions
  to the number of match slots supplied. A search can still scan the full input.

### Execution and host access

- With `--parallel-io`, native Linux, macOS and Windows can schedule
  simultaneous reads and writes on split network endpoints alongside
  independent file operations and computation.
  This requires a supported parallel `join_all` group.
- Native Windows builds use held directory handles. Guarded groups can
  include positioned reads, writes and syncs. A synchronous disk read can
  overrun its deadline. Directory sync reports `SyncUnsupported`.

- Exact socket transfers check cancellation between host calls and report
  partial progress. With `crank-stream --network --clock`, a live deadline
  bounds blocked transfers on supported hosts. Windows Node uses private
  nonblocking pipes. WASI Preview 1 requires a host with polling and
  nonblocking socket support. A copied token preserves its original state.
  Use `net.CancelSignal` with `read_exact_interruptible` or
  `write_all_interruptible` for cancellation from a sibling task. The WASI 0.2 adapter also accepts `--cancel-stdin`
  for preopened transfers. A blocking host call can delay cancellation.
- Direct Wasm distributes surplus compute tasks across workers and the caller.
  This scheduling applies only to the experimental worker runner.

- [Runtime-sized work batches](../reference/work.md) divide a range among
  structured tasks on all four engines. An atomic cursor hands each chunk
  to one worker. Cancellation closes admission, and joining waits for
  previously claimed work.
- [Scoped worker teams](../../tools/checks/native_team/README.md) let C11 hosts on
  Windows and POSIX submit bounded batches to a pure Crank export.
  Cancellation stops new claims. Jobs already running finish before the team releases their storage.
- [Parallel file I/O](../design/threads-and-task-io.md#parallel-file-io)
  supports groups of 2 to 32 direct reads, positioned reads, writes and
  syncs with `--target native --threads 2 --parallel-io` on hosted Linux,
  macOS and Windows. The host must permit reordering across files and provide
  stable inputs, exclusive outputs and independent storage budgets.
  Deadlines require the separate read options.
- [Guarded writes](../design/threads-and-task-io.md#guarded-writes) require
  separate storage and failure budgets. Read deadlines also support
  `fs.read_at` on regular files.
- [Explicit name records](../../tools/connected_stream/names.md) select a
  numeric destination already allowed by the host. No DNS lookup occurs.

- [Wasm workers](../reference/wasm-workers.md) accept
  `crank run-wasm-workers FILE --wasm-backend direct`. Clang remains the
  default. Both runners require trusted programs and Node. Both accept
  floating-point scalars and fields of flat records. The
  [mixed-precision example](../../tools/checks/wasm_thread_probe/spawn_float.crk)
  checks both widths. Floating atomic operations compare IEEE bit patterns. Ordinary Wasm builds stay sequential.
- [Grouped read deadlines](../design/threads-and-task-io.md#file-read-deadlines)
  combine `--parallel-file-reads --threads 2 --file-read-deadlines` on
  hosted Linux and macOS native builds. An alias or FIFO keeps the whole
  group on the caller. A blocking system call can outlast the deadline.
- [Typed TCP connections](../reference/net.md) use `--network` on all
  four backends. Hosted Clang and Direct Wasm use the [`env` network
  channel](../../HOST-ABI.md#network-channel) with Node. WASI Preview 1 can
  [claim one preconnected stream or request one dial or accept](../../tools/wasi_socket/README.md).
  Freestanding Wasm and component builds reject `core:net`.
- On POSIX and Windows, guests can request a single dial or accept.
  [Ordered TCP batches](../reference/net.md#ordered-batches) keep
  application state across two to eight explicitly granted connections.
  One socket is active at a time.
- The [launcher](../../tools/connected_stream/README.md#accept-in-order)
  can accept up to eight explicitly granted peers in order on an inherited
  POSIX listener or a Windows shared listener. Each client gets a fresh
  guest. With `--parallel-peers`, sessions start after the entire grant
  list has been admitted. On POSIX and Windows, [`--poll-peers`](../../tools/connected_stream/README.md#multiplex-guest-pipes-and-sockets)
  uses one event loop after the same ordered admission. With
  [`--peer-workers N`](../../tools/connected_stream/README.md#start-guests-as-peers-arrive),
  the launcher admits up to 32 exact grants as slots become available.
  It runs at most eight guests at once. The first
  failure in grant order determines the result after all sessions finish.
- On Linux with `/proc/self/fd`, `--scratch-files` gives each guest a fresh
  directory. The [TCP example](../../tools/connected_stream/reverse.crk)
  stages records and sends them in reverse order using sequential tasks
  on all four backends. The launcher removes the directory after the
  session. The caller must bound disk use.
- [Host waits](../../tests/test_host_sleep.py) check clock failures and early
  wakes. Environment lookup matches the full name before the first `=`.
- On Linux, [process capture](../reference/process.md) with `run_limited`
  or `run_timeout` and a limit below the maximum `usize` stores at most
  `limit + 1` bytes per temporary file. `run_group_timeout` can stop the
  original process group. Only the direct child is reaped.
- [WASI filters](../guides/wasi-held-streams.md) can read a regular file
  and create a new output file under trusted preopened directories. The
  transform receives only bytes. Keep the directories stable during setup.

### Compiler and tools

- Loop exit validation checks proposed bounds against live facts across
  mutations and backedges. Rejected proposals retain runtime checks.
- Hosted native SIMD supports floating-point mask selection and paired
  `f32` reduction. Direct Wasm adds wrapping subtraction and multiplication
  and floating-point operations. Use `--scalar` to opt out on hosted builds.
- Run `python3 tools/checks/native_cross.py` for local cross-build checks.
  These check target binaries without executing them on macOS or Windows.

- The [SIMD lane test](../../tests/test_simd_lane_parity.py) checks mixed
  integer and floating-point operations against scalar expectations, including
  signed zero and last-lane failures. The default `simd-v2` profiler covers 100 opcodes.
  Use `--simd-model simd-v1` to replay the original 74 prices.
  Compare only runs using the same model. Emulation cannot establish performance on AArch64 hardware.
- [Direct Wasm DWARF](../../HOST-ABI.md#debug-data) adds eligible tagged
  enums, fixed arrays and stable aliases of mutable slice elements.
  [C binding checks](../../tests/test_c_module_alignment.py) verify imported
  record alignment. The [language server](../../tests/test_lsp_dependencies.py)
  refreshes open importers after dependency edits.
- `crank test` applies `--steps` to each interpreted test and
  `--compiled-timeout-ms` to each compiled test result. The wait can
  include host startup and excludes compilation. Documentation tests
  inherit the budgets. The compiled wait does not cover an example's `main`.
  [Native coverage](../../tests/test_native_coverage.py) counts emitted
  statement lines with `--backend native --native-coverage`. Use the
  interpreter for branch coverage.
  [Fuzz replay](../guides/fuzz-inputs.md) can minimize interpreter step
  exhaustion while preserving the original source location.
- [Repeat builds](../../tests/test_reproduce_check.py) with
  `--reproduce-check` compare fresh artifacts within one process and checkout.
  [Direct Wasm release reuse](../guides/compiler-guide.md) with `--reuse-direct`
  checks inputs and outputs in a trusted, single-writer directory before
  skipping lowering and emission.

### Private experiments

[Windows read groups](../../tests/test_task_file_windows_identity.py) and
[Mach-O object and archive imports](../../tests/test_macho_objects.py)
have cross-build checks. Both need native host execution before public use.

The [single owner](../../tools/checks/single_owner/README.md) remains a test
implementation. The allocator tests do not permit transferring an arena.

## Running the checks

Run these checks at the repository root with the [CI tools](../guides/ci.md).
Each group exercises a specific contract. A skip leaves that host or tool
unverified. Run the complete compiler suite and the benchmark gates on the
same revision before promoting a change.

## Concurrency

A busy pool must make reclaimed slots available without losing a live task.
A worker that arrives after its pending ticket timed out must never run it.
The file tests cover identity, fallback and the private cancellation adapter.
Reads run on the caller by default. Hosted Linux, macOS and Windows
builds with `--parallel-file-reads --threads 2 --target native` can schedule
eligible groups. If the first and last reads alias the same file, the entire
group must run on the caller in spawn order. Check that each read runs
once. Check independent writes and alias fallback separately with
`--parallel-file-writes`. For `--parallel-io`, check mixed groups, shared
read-only write inputs, per-operation rights and failure of the last
identity check. Verify that every call finishes once and that the first
error in spawn order propagates. Compare `crank effects` candidates with
the `guarded_io` entries in `build.json` for a build with `--build-facts`.

For both Wasm runners, check eight workers on groups
of nine and the single worker used for pairs. Check file overlap,
directory grants and cancellation on each supported host. For [channels](../reference/sync.md),
verify ordered delivery after sender cleanup and checked failures on
closed, full and empty channels.

```sh
python3 -m unittest discover -s tests -p 'test_parallel_io*.py'
python3 -m pytest -rs tests/test_task_file_*.py tests/test_parallel_file_reads_cli.py tests/test_file_read_deadlines_cli.py tests/test_native_parallel.py tests/test_wasm_workers_cli.py
python3 -m pytest -rs tests/test_stream_workers.py tests/test_wasm_worker_io_cancel.py tests/test_worker_grant_parity.py
python3 tools/checks/wasm_thread_probe/run.py
PYTHONPATH=tests python3 -m unittest test_task_file_writes test_parallel_peers test_stream_names
python3 -m pytest -rs tests/test_direct_wasm_worker_pool.py tests/test_direct_wasm_worker_stack.py
python3 -m pytest -rs tests/test_threaded_hosts.py tests/test_native_task_execution.py tests/test_windows_native_team.py
./crank test tests/pass/sync-channel-blocks.crk --backend all
./crank test tests/pass/sync-channel-records.crk --backend all
python3 -m unittest discover -s tests -p 'test_task_scope.py' -k private_record_channel
./crank test tests/pass/sync-channel.crk --backend all
./crank test tests/pass/sync-channel-typed.crk --backend all
./crank test tests/pass/sync-channel-tasks.crk --backend all
```

## Language and library checks

Check overlapping loans and rejected field types alongside successful cases.
Exercise the JSON reader with a line split across chunks and a final line
without a newline.

```sh
python3 -m pytest -rs tests/test_affine_subslices.py tests/test_derived_order.py tests/test_derived_generic_order.py tests/test_stored_views.py tests/test_owner_transfer_model.py tests/test_parse.py tests/test_json_differential.py
python3 -m pytest -rs tests/test_generic_data_bounds.py tests/test_derived_hash.py tests/test_single_owner.py tests/test_map.py tests/test_utf8.py
python3 -m pytest -rs tests/test_derived_describe.py tests/test_concrete_associated.py tests/test_config_detail.py tests/test_regex_differential.py
./crank test tests/pass/json-lines.crk --backend all
./crank test tests/pass/parse-detail.crk --backend all
```

## Borrowed dispatch

[Selected trait calls](../reference/borrowed-dispatch.md) must agree across
native, Clang Wasm and Direct Wasm. Invalid selections and escaping borrows
must fail before producing artifacts. Repeat the build option for each trait
and its fixed list of records. Shared parent methods use a single indirect caller.
Source-level `ref dyn Trait` and `mut dyn Trait` parameters work without build options. Check
that forwarding preserves the loan and that capture or task transfer fails.
Multi-method views keep a two-word layout and share one table per trait
and concrete record. Exclusive views must reject live aliases and preserve
receiver mutations after return. An immutable local `ref dyn` view must
prevent writes to its receiver through its last use. Returned exclusive views suspend their parent through the last child use.
The [IR checks](../../crank_lang/ir/dyn_dispatch_verify.py) replay receiver,
slot and method identities.

```sh
python3 -m pytest -rs tests/test_borrowed_dispatch*.py tests/test_traits.py tests/test_dyn*.py
./crank test tests/pass/traits-method-bounds.crk --backend all
./crank test tests/pass/dyn-methods.crk --backend all
./crank test tests/pass/dyn-mutable.crk --backend all
./crank test tests/pass/dyn-local.crk --backend all
./crank test tests/pass/dyn-record.crk --backend all
./crank test tests/pass/dyn-fallible.crk --backend all
```

## Networking

The [TCP launcher](../../tools/connected_stream/README.md) must enforce
endpoint grants and clean up idle connections on Windows and POSIX.
Inherited connections and listeners use POSIX descriptors or Windows
socket sharing. Both paths must restore the original blocking mode.
Frame forwarding must agree across all four backends on short chunks,
missing rights and partial frames. Verify that a grant mismatch prevents
socket creation and a wrong first client ends the attempt. Exercise
guest-request batches and shared listeners separately. On Windows check
that ordinary Wasm output stays on local stderr during a typed session.
Check `--peer-workers` with more grants than slots and `--parallel-peers`
with a denied final peer. Run the Windows cases on Windows before
claiming host parity.

```sh
python3 -m pytest -rs tests/test_net_batch.py tests/test_net_batch_windows.py tests/test_shared_socket_peers.py
python3 -m pytest -rs tests/test_wasm_net.py tests/test_wasm_network_adapter.py
python3 -m pytest -rs tests/test_net_endpoints.py tests/test_net_connection.py tests/test_net_exact.py tests/test_connected_stream.py tests/test_network_policy.py tests/test_stream_framing.py tests/test_stream_read_exact.py tests/test_stream_peers.py tests/test_stream_names.py
```

## SIMD

Compare integer and floating-point masks against scalar results on x86-64 and AArch64. Check
that v128 modules retain call targets, typed errors and debug locations.
Hosted native x64 and ARM64 builds and hosted Direct Wasm builds use
[packed lowering](../../SPEC.md#explicit-simd) for supported operations
by default. Use `--scalar` for comparison. The structural
decoder does not authorize instruction weights for the performance gate.

```sh
python3 -m pytest -rs tests/test_simd_*.py
# On Linux with QEMU, Zig, Clang and LLVM objdump
python3 tools/checks/simd_native_probe/arm64.py
python3 tools/profiling/simd_pricing_probe/run.py --include-narrow --require-complete
```

## Platform parity

Run the native cases on their target hosts. Check macOS explicit ThinLTO
and full LTO, Windows child-handle cleanup, and borrowed WASI cancellation
during input, output and flush. Test `run-wasi-filter` on both Wasm backends with explicit stream
grants. Track host-specific exclusions in the [CI guide](../guides/ci.md).

```sh
python3 -m pytest -rs tests/test_macho_objects.py tests/test_stream_scratch.py tests/test_host_sleep.py tests/test_native_lto.py tests/test_process_windows_*.py tests/test_process_timeout.py tests/test_process_capture.py tests/test_wasi_held_streams.py tests/test_wasi_preopen_streams.py tests/test_wasi_preopen_cli.py tests/test_fs_failures.py
```

## Tooling

Verify numeric Wasm parameter types and lexical scopes with LLVM. Trace
mutations of outer locals from inside nested blocks with Node. Check that lock diagnostics
identify stale compiler, root and file digests without rewriting the lock.

```sh
python3 -m pytest -rs tests/test_direct_wasm_dwarf.py tests/test_crank_lock.py tests/test_build_facts.py tests/test_reproduce_check.py tests/test_fuzz_cli.py tests/test_fuzz_differential.py
python3 -m pytest -rs tests/test_test_runner.py tests/test_doc_tests.py tests/test_native_coverage.py tests/test_direct_artifact_reuse.py tests/test_c_module_alignment.py tests/test_lsp_dependencies.py
```
