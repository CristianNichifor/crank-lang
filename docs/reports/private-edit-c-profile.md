# KV private edits through hosted C

The retained module store rechecked one of 31 modules per edit. Sharing a
call-graph scan between arena and library pruning reduced compiler instructions
on each edit. The store edit still exceeded 200 ms. Peak retained memory was
16.03 MB, below the 20 MB limit, and the cold request used 0.4% fewer
instructions. All 124 benchmark answers matched fresh checking and C emission.

## Measurement

Run on Linux 6.8, AMD EPYC-Rome, CPython 3.14.0, with `ff42617a3` as the base.
The candidate used the request-local graph change in `566a4dd72`. The two trees
took turns on the same input directory in two rounds, reversing their order in
the second round. Each round timed three cold requests, three unchanged
requests and three edit-and-revert pairs per file. The benchmark includes
source reads, checking, specialization, lowering, joining and the C bundle in
memory. Explicit collection ran after each request with automatic collection
disabled. The wall-clock ranges reflect concurrent work on the host.

```sh
mkdir -p /tmp/crank-kv-base
git archive ff42617a3 | tar -xf - -C /tmp/crank-kv-base
python3 tools/bench/benchmark_private_edits.py --base /tmp/crank-kv-base \
  --projects kv --samples 3 --rounds 2 --collection off --emit-c \
  --profile-passes --json /tmp/crank-kv-private-edits.json
```

| Request | Base ms, median (range) | Candidate ms, median (range) | Base M instructions | Candidate M instructions | Instruction change |
| --- | ---: | ---: | ---: | ---: | ---: |
| Cold | 1,056 (978–1,295) | 1,157 (985–1,640) | 4,759.7 | 4,742.2 | −0.4% |
| Unchanged | 71 (64–82) | 85 (62–99) | 314.4 | 293.0 | −6.8% |
| `main.crk` | 215 (176–281) | 243 (187–513) | 968.7 | 950.7 | −1.9% |
| `store.crk` | 279 (246–342) | 329 (242–538) | 1,197.0 | 1,177.5 | −1.6% |
| `commands.crk` | 102 (91–112) | 98 (75–313) | 409.1 | 387.9 | −5.2% |

Instruction columns give the minimum user-space hardware count across samples.
The cold wall-clock figures do not establish the 1% wall-clock bound on this
shared host. A separate fresh-process `crank build --emit c --release --target native`
comparison on the same KV sources used 4,117.9M instructions at the base and
4,059.5M at the candidate, medians of three runs (−1.42%). All six ordinary
builds wrote byte-identical `module.c`.

A separate `tracemalloc` replay retained 15.89 MB at base and 15.90 MB at the
candidate after the first request. The peak over the edits and reversals was
16.02 MB at base and 16.03 MB at the candidate. A correctness replay checked
canonical IR following each edit and each reversal. Every timed bundle's digest
was checked against the complete fresh hosted bundle, including the split units.

## Passes

The baseline `cProfile` replay found three overlapping C reachability walks on
the KV edits. They ran for arena pruning, library pruning and directory-effect
selection. `HostUses._scan` was the largest single repeated function by
self time across these edits on CI Python. Those operations can start at different
roots while sharing the same direct-call facts on the same IR. The backend now
shares those facts within one request and drops the graph if pruning or
destruction lowering replaces the IR.

The pass medians below come from a separate candidate replay with
`CompilerProfiler`. Specialization includes the concrete recheck. Other
lowering includes ownership, origins, arena provenance and verification.
Explicit collection is from the uninstrumented timing run and falls outside
the save-to-C total.

| Edit | Discovery and interface work | Source checking | Specialization | Other lowering | Join and C emission | Collection ms, median (range) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `main.crk` | 30 ms | 44 ms | 16 ms | 54 ms | 94 ms | 91 (56–121) |
| `store.crk` | 38 ms | 81 ms | 28 ms | 65 ms | 88 ms | 87 (53–116) |
| `commands.crk` | 13 ms | 5 ms | 2 ms | 7 ms | 76 ms | 86 (59–175) |

In a targeted store-edit run, timing top-level checker bodies attributed
29.6 ms of process CPU time to 48 checks of `map.crk` bodies and 23.6 ms to 24
checks of `sort_by.crk` bodies. Ten generated closure bodies accounted for
16.3 ms of the latter. The edited module's own bodies took 10.9 ms. Adapting the
generic AST tree copier to closure templates saved about 1% of store checking
instructions on Python 3.14 and was left out.

Use the body-check replay to reproduce the attribution with the current tree.

```sh
python3 tools/bench/benchmark_private_edits.py --projects kv --samples 1 \
  --collection off --emit-c --profile-bodies --json /tmp/crank-kv-bodies.json
jq '.projects.kv.candidate[0].body_checks["store.crk"]' /tmp/crank-kv-bodies.json
```

Each edit and reversal reports the top-level body checks and process CPU
nanoseconds by defining file. Sum the `source` and `concrete` rows for the
totals above. The source checker generates and checks closure
specializations, and the concrete checker rechecks lowered bodies as needed.
The closure fields are subsets that include lifted literals and copies
specialized for closure calls. Bundled paths start with `<compiler>/`. The
replay compares canonical IR and C bundles against fresh compilation and
runs outside the latency, memory and pass measurements.

A follow-up experiment can test reusing concrete imported instance checks. In
particular, a private change in `store.crk` leaves the generic declaration
texts in `map.crk` and `sort_by.crk` unchanged. The reuse key would also need
the concrete arguments, resolved trait implementations, closure target and
captures, declarations read by the body, and source positions. This needs the
invalidation and recovery checks before it can shorten the production path.

## Generated program

Both compilers built byte-identical native release executables with Clang
22.1.8 using `scripts/bench_cachegrind.py build --workloads kv`. On the
medium batch workload, three runs under `tools/icount.c` gave 60,920,711
instructions at base and 60,920,700 at the candidate by median. The hardware
count ranges overlapped (60,920,685–60,920,762 and 60,920,655–60,920,782).
All outputs and final stores matched byte for byte.

## Follow-up after #373

On the #373 tree, the body replay counted 48 checks of imported map bodies
and 24 of sort_by on each store edit and reversal. Ten of the latter were
closure specializations. The two compiler changes in `1774c4a47` leave
those checks in place. The frontend skips the search for generic callers
when no callee needs per-instance checking. C emission checks for error
payloads once per error enum in each layout registry.

The comparison used the command above with #373 as the base, three samples
in two alternating rounds, and pass profiling off. Times are medians on a
shared Linux x86-64 host with CPython 3.14.0. Instruction counts are minima
in millions.

| Request | #373 ms | Updated ms | #373 instructions | Updated instructions |
| --- | ---: | ---: | ---: | ---: |
| Cold | 937 | 917 | 4,748.3 | 4,697.6 |
| Unchanged | 62 | 55 | 293.0 | 282.6 |
| main.crk | 191 | 173 | 950.2 | 934.4 |
| store.crk | 242 | 229 | 1,176.8 | 1,161.7 |
| commands.crk | 78 | 81 | 388.0 | 377.5 |

All 124 comparisons matched fresh checking and C emission. Both trees
retained at most 16.06 MB. A separate native release build produced
byte-identical KV C text and executables. The store edit still exceeded
200 ms. Commands took 3 ms longer by median, with paired changes ranging
from a 1.7% decrease to an 8.3% increase.

## Three-project check after #377

At `9b2b453b6` on Linux x86-64 with CPython 3.14.0, all 121 comparisons
matched ordinary checking and fresh hosted C emission. Each private edit
rechecked a single module. This run measures the current compiler on a shared
host. Use a paired run to attribute a change to a patch.

```sh
python3 tools/bench/benchmark_private_edits.py --samples 3 --collection off \
  --emit-c --profile-passes --profile-bodies --json /tmp/crank-three-projects.json
```

| Request | Median ms (range) | M instructions |
| --- | ---: | ---: |
| KV main | 179 (173–199) | 935.3 |
| KV store | 244 (238–279) | 1,163.4 |
| KV commands | 80 (77–81) | 378.3 |
| Slowest edit-reuse median, loop constant | 171 (168–179) | 788.1 |
| Generated constant | 138 (129–168) | 583.3 |

KV retained 16.06 MB after edits and reversals. The store edit was the
only median over 200 ms. In a separate replay of that edit and its reversal,
C emission took 70–71 ms, checking took 58 ms and specialization plus
specialization checking took about 25 ms. These are exclusive phase times
rounded to milliseconds. The body profiler recorded 48 map checks and 24
sort checks per store edit, including 10 closure checks in the sort module.
Those counts identify repeated work. They do not establish that it is safe
to keep a specialized body when the caller changes.

## Repeatable checks on GitHub Actions

Run the [private edit evidence workflow](../../.github/workflows/private-edit-evidence.yml)
on the revision under study. It also runs on pull requests into dev that
change the workflow, its runner or its fixtures. The report appears in the
job summary. The artifact includes the checkout revision, host details,
schedule, per-request records and KV results.

Each compiler worker stays alive for three passes over the same 80 requests.
The first request of passes two and three restores the original sources,
including the original set of files. Each answer must agree with fresh
compilation and with the corresponding answer on the first pass. The report
separates invalid edits that preserve published state, undo repairs, private
edits with module hits and successful whole-program fallbacks. Compare the
resident memory of the module process across passes. Its RSS includes the
Python runtime and allocator, so growth alone cannot establish a leak.

Three separate KV processes each time three edit-and-revert pairs per file.
The store median covers 18 requests through hosted C emission. It excludes
native compilation, linking and explicit collection. The 200 ms target is
reported independently of correctness. The KV retained allocation figure
comes from Python allocation tracing after collection, in decimal MB. It
measures different data from the stress worker's RSS in MiB.

A mismatch or missing required coverage fails the job. Inspect
`results/evidence.json` for the failed check and `results/stress/report.json`
or `results/kv.json` for its underlying measurements. A run interrupted
before the report is written can still have partial artifacts.

Pull requests run four jobs in parallel. Each artifact includes its own
revision and host in `host.txt`. Compare the two revisions within each job.

- `private-edits-control-x64-*` and `private-edits-control-arm64-*` contain
  `comparison.json` for the PR against its base and `control.json` for the PR
  against itself. Each runner performs both trials. Read `control-summary.md`
  for six paired rounds per trial, with the same sample counts on each host.
- `private-edits-paired-*` contains the uninstrumented comparison. The job
  alternates revision order across two rounds for KV, the edit-reuse workload,
  the generated project, the formatter and the build tool. `paired.json`
  contains both sets of samples. `paired.md` compares medians within each
  round and marks unavailable instruction counts as `n/a`. `paired-kv.md`
  summarizes the KV results.
- `private-edits-sustained-*` contains the sustained replay and the
  single-revision emission profiles. On pull requests it also includes
  `paired-profiles.json` and `paired-profiles.md` from an instrumented KV
  replay of both revisions on this runner. Use these for pass timings and
  body counts. The job summary and `paired-phases.md` compare the costs
  for each edit and undo using the same recording. Exclude these profiles
  from the uninstrumented timing comparison.
  Earlier runs such as [#452](https://github.com/CristianNichifor/crank-lang/actions/runs/52450062877)
  stored the instrumented pair in `private-edits-paired-*`.

### Compare phase costs for the same edit

In the root of a checkout, point the following command at a downloaded
sustained artifact. It reads the saved profiles without running the workload.

```sh
python3 tools/bench/private_edit_evidence.py --paired-profiles ARTIFACT/paired-profiles.json
```

Read each file, direction and round separately. The largest candidate
cost is first. Positive changes mean the candidate spent more time in that
phase. The comparison sums exclusive time for repeated phase names and
checks the totals against the module request and C emission event trees.
The row for each enclosing phase covers only its own work. The tool rejects
missing passes, incompatible phase names and incomplete verification.
Use the paired timing job to assess latency. Profiling adds overhead.

### Reading the 200 ms store target

Each six-round comparison reports the two revisions separately. For each
revision, 18 timed store edits alternate with 18 undos. Read each median
alongside the count of requests that completed within 200 ms. A fast edit
can otherwise hide a slow undo. Peak retained bytes cover all edited files
in the separate memory replay. The same-revision control contributes no
samples to these absolute counts. Compare runners separately.

### Interpreting the 1% cold overhead target

Use the two JSON files from one control artifact. The report checks architecture
and Python version, but those fields alone cannot identify a runner. Keep each
runner separate, including the two-round comparison from the five-project job.

For each of six rounds, divide the candidate's median cold time by the base
median. Repeat with the same revision on both sides. Take the largest ratio
or reciprocal from those six controls as a sensitivity factor. Divide the
smallest comparison ratio by that factor and multiply the largest by it.
If the resulting range stays at or below 1.01, the report marks this run
**within** target. If the entire range exceeds 1.01, it marks **above**.
Otherwise the result is **unresolved**. The report uses unrounded ratios.

One noisy round can leave the result unresolved. This check asks how the
conclusion would change under the observed control variation. It provides
no statistical confidence guarantee, and host load can change between
trials. Repeat the run before drawing conclusions across projects or hosts.

For example, the [#465 controls](https://github.com/CristianNichifor/crank-lang/actions/runs/52531392576)
leave both results unresolved. On ARM64, all six comparisons met the 1% target,
but one identical-revision round took almost twice as long in the second arm.
On x64, three comparisons met the target and the largest control factor was
about 1.20.

## Paired check in #389

The [x86-64 Linux run](https://github.com/CristianNichifor/crank-lang/actions/runs/52131080915)
compared `a18a3f989` with the PR merge tree `7ba070501` on Python 3.14.0.
All 404 answers across KV, edit-reuse and the generated project matched
ordinary checking and fresh C emission. Each revision ran two rounds in
opposite order. KV had six cold and unchanged samples and twelve samples
per edited file including reversals. Timings below are in milliseconds.

| KV request | Base median (range) | Candidate median (range) |
| --- | ---: | ---: |
| Cold | 732 (713.5–830.4) | 707 (696.1–813.1) |
| Unchanged | 47 (44.5–49.4) | 47 (45.1–50.1) |
| Main | 143 (139.2–154.0) | 144 (137.5–151.1) |
| Store | 188 (181.5–211.6) | 187 (177.7–198.0) |
| Commands | 66 (63.3–67.0) | 65 (59.5–69.6) |

Both store medians were within 200 ms on this runner. The paired change
ranged from −1.1% to +2.1% across rounds. Peak retained KV allocations
were 16.13 and 16.14 MB respectively. Cold timing varied by project.
The paired cold change was −3.6% on KV, +1.6% on edit-reuse and −0.7% on
the generated workload. The runner denied hardware counter access. These
measurements leave the 1% cold overhead bound across projects unresolved.

In a separate profile of the candidate's forward store edit, C emission
accounted for 51.6 ms and checking for 45.0 ms of exclusive time. Both
revisions checked 48 map bodies and 24 sort_by bodies, including 10 closure
checks in sort_by. The [reuse conditions](../design/private-edit-design.md#dependency-check-after-377)
still apply.

A separate 240-request replay per worker recorded zero correctness or
coverage failures. Module RSS ended the three cycles at 92.8, 93.3 and
93.8 MiB and peaked at 98.7 MiB. An independent set of 18 store edits and
reversals had a 185.7 ms median (179.9–198.1).

## Whole-program parity in the build tool

The [first three-application run](https://github.com/CristianNichifor/crank-lang/actions/runs/52190940865)
found a difference in the original build tool and again after editing
`messages.crk`. Both the PR base and the candidate lacked the
`supplied_type` marker on the joined `core:map.get` specialization for
`plan:graph::Maker`. A clean build saw a cleanup implementation from
another module. The module lowering the specialization independently did
not see it. Whether a type came from the caller must be independent of
the other modules in scope.

The paired KV profiles and the paired KV, edit-reuse and generated
measurements remain separate from the three-application replay. The
replay checks KV, formatter and build tool against clean compilation
on the candidate, including edit reversal and recovery after an error.
Do not use the pre-fix build tool run as a performance baseline.

## Reusing runtime and declaration scans

[Paired experiment](https://github.com/CristianNichifor/crank-lang/actions/runs/52228430646)
against `5ea38a206` on a shared x64 runner with Python 3.14.0. Two rounds
alternated compiler order. Each used three samples with C emission enabled.
The prototype reused identical text only under an unchanged symbol map.
The separate profiled replay avoided 171 scans on a KV edit, 317 on the formatter
and 272 on the build tool. Fresh answers agreed across the 240-request schedule.

| Edit | Base median ms | Prototype median ms |
| --- | ---: | ---: |
| KV store | 167.35 | 165.76 |
| Formatter options | 148.62 | 144.84 |
| Build tool messages | 132.67 | 128.10 |

KV retained up to 17,002,580 bytes after editing. Cold wall time rose 2.73%
on edit-reuse and 1.68% on the build tool in the second round. Both fell in
the first round. Instruction counters were unavailable, so these results
cannot establish the 1% cold budget. The prototype was dropped. Keep all
five projects in paired runs to catch regressions outside KV.
