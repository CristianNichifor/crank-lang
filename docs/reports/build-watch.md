# Save latency for hosted native watch

Run the paired benchmark on Linux with the checkout's Python and Clang toolchain.

```sh
python3 tools/bench/benchmark_build_watch.py --samples 3 --lines 150 --modules 3 --verify-recovery --profile-linked --json outputs/build-watch.json
```

The benchmark uses two resident watch instances. The fresh arm checks and
lowers the whole program on every save. The incremental arm keeps the module
store. Both use hosted scalar debug builds, with one native object compiler job
and a private object and link cache per arm. Each arm gets an untimed seed
build. Every timed save gives the same leaf worker's return a new integer
offset, so no previously built object can satisfy that changed unit. The arms
take turns going first. Each watch round receives the edited file directly,
which excludes polling, debounce and process startup.

The clock starts before the source write. Save-to-C ends when the C bundle
reaches native artifacts generation, before object compilation and linking.
Save-to-published ends at the watch publication callback. Save-to-running ends
when the newly installed executable produces its output and exits. This last
measurement includes launching the native executable and running the benchmark
program. The JSON includes every sample and the object reuse counts. Console
output summarizes the median and range for each milestone.

Every build pair must agree on diagnostics, the complete in-memory C bundle,
the published C, header, manifest and layouts, and the executable's output and
exit status. An independent expected output is calculated from the workload
and edit offset. An incremental fallback or mismatched answer fails the run.
The timing excludes parity reads and comparisons. The typed IR sidecar
contains compiler counters and internal identifiers, and has its own parity
contract.

## Native recovery after a public edit

The candidate workflow also runs `--verify-recovery` after the timed saves.
It starts two new watch instances with `--build-facts`, `--check-items` and separate caches.
A new parameter in a worker makes the unedited caller invalid. Both watches
must report the same E108 error, retain every published file and the object
cache receipt, and still run the previous executable. Repairing the caller
adds seven to the expected output. Breaking a documentation link in that
worker must produce E821 at the same location in both arms. The incremental
arm must still use module lowering. The test verifies the previous publication
again and repairs only the link while preserving file size and timestamp.
A further valid source edit reaches the native linker. Both watch instances
pass it a missing object and must retain the previous executable, generated
files and all native JSON receipts. Retrying without the missing object
must publish the edited result with identical source bytes.
Reverting both files restores the initial output and the original C, header, manifest and layouts.

Each successful round checks `build.json` against the generated sources,
runtime headers observed during the build and actual output files. This
covers the separately linked Linux stack watch. The `recovery` field holds
digests and object reuse counts. Executable and typed IR digests are checked
against each arm's own files because debug paths and analysis counters can
differ. The timings and the base comparison exclude these recovery rounds.

## Native stage profiles for shared and foreign saves

The hosted trial passes `--profile-linked` to the same harness on the base
and candidate revisions. This adds six cases under `profiled_linked`, outside
the timed workload. A shared library gets an initial build, a comment edit
and a body edit. Each image is called from a new Python process through
its generated binding. An executable linked to C gets an initial build,
a replacement of only the foreign object and a Crank body edit. External
C compilation finishes before the corresponding watch round starts.

Each case compares fresh and incremental lowering, checks the generated
C and public files, runs the client against an independent expected value
and verifies the receipt against the actual inputs and outputs. The shared
comparison uses an internal fresh-lowering reference. The CLI still
requires incremental watch for shared libraries. The workflow compares
driver invocation counts only for matching source, provider and edit order.

The `stages` records include calls and inclusive nanoseconds for tool lookup
(`which`), compiler identification, dependency scanning, object validation,
compilation, foreign input checks and staging, linking, cache publication,
installation and receipt production. The `link_driver` row counts actual
driver launches within `_link_reusing`. Zero calls on a comment edit can
indicate image reuse. The `compiler_sha256` stage reads current compiler
sources as part of `_with_build_facts`.

For a foreign link, `link_driver_trace` times Clang's `-###` query on the
exact link command. An ordinary staged Linux link can run the query in
parallel. A wrapper, custom linker, configuration file or LTO build uses
the serial path. In both cases `link_tool_identity` resolves the selected
linker and reads its bytes after linking. On the serial path this stage
also includes the query.

Read `profiled_linked.foreign_object.stages.incremental.link_and_identity`
for an edit to the C object alone. The same fields appear for the other
edits and fresh lowering. `inclusive_ns` spans the first start to the last
finish, including any gap. `driver_intervals_ns`, `trace_intervals_ns` and
`identity_intervals_ns` contain start and finish pairs relative to that
first start. `overlap_ns` counts only the time the link driver and query
ran together, excluding any gap between driver attempts.

| `trace_mode` | Interpretation |
| --- | --- |
| `parallel` | The link and query were scheduled together. Observed overlap can still be zero. |
| `serial` | Identification issued the query after the link. Overlap is zero. |
| `unavailable` | The compiler did not expose a separate trace interval. Overlap is null. |
| `none` | No query was needed. Overlap is null. |

These observations diagnose work and overlap on a single save. A speed
comparison needs repeated equivalent edits on the same host.

### Observed linker overlap in #527

All 18 candidate queries ran entirely within the corresponding link
driver interval. The [PR run](https://github.com/CristianNichifor/crank-lang/actions/runs/53011152921)
tested `19b62f35` on x64. The [merged run](https://github.com/CristianNichifor/crank-lang/actions/runs/53014983316)
tested `b7efc9f2` on x64 and ARM64. Each compared with `4ac253c2` on the
same runner using Python 3.14.0 and Clang 18.1.3. The base included the
query in identification and exposed no separate overlap measurement.

Times are in milliseconds. Each row covers three foreign cases under both
lowerings. The window runs from the first driver or query start through
linker identification. The last column isolates the incremental save that
replaced only the C object.

| Run and CPU | Candidate overlap range | Median window, base → candidate | Object-only window, base → candidate |
| --- | ---: | ---: | ---: |
| PR, EPYC 7763 | 20.86–21.44 | 58.77 → 41.72 | 59.31 → 41.78 |
| Merged, EPYC 7763 | 22.20–23.66 | 60.85 → 44.12 | 58.75 → 42.45 |
| Merged, Neoverse N2 | 13.70–14.26 | 42.62 → 31.36 | 41.11 → 31.44 |

The linked profiles omit total save-to-running time. The separate scalar
workload timed five edits per lowering, each reusing seven of eight
objects. Incremental medians rose on both x64 runs and fell slightly on
ARM64. The revisions ran in separate blocks, so these results cannot
establish an overall speedup.

| Run | Median receipt time across 12 linked observations, ms | Median scalar save to running, fresh ms | Incremental ms |
| --- | ---: | ---: | ---: |
| PR x64 | 17.58 → 9.59 | 157.45 → 157.50 | 153.12 → 153.90 |
| Merged x64 | 17.47 → 9.64 | 158.45 → 163.43 | 156.53 → 159.58 |
| Merged ARM64 | 13.02 → 7.42 | 121.42 → 118.02 | 117.74 → 117.23 |

Each comparison matched sources, providers and edit order. Fresh and
incremental checks agreed on generated C, public files and client output.
Each object-only edit reused four generated objects and linked once.
Shared comment edits skipped linking. Rejected caller, documentation and
link edits preserved the previous publication on each candidate. To assess
end-to-end latency, record linked save milestones and alternate revisions
with an independent control on each host.

## Linked saves through client launch

Select `linked_saves` in the [watch and editor workflow](../../.github/workflows/watch-editor-evidence.yml)
to run the linked comparison separately from the native stage profiles.
It shares the revision selectors and balanced process schedule of the
[scalar comparison](#interleaved-native-saves). To measure both Linux
architectures on the current dev revision and its first parent, run

```sh
gh workflow run watch-editor-evidence.yml --ref dev -f linked_saves=true -f include_arm64=true
```

The base, candidate and an independent copy of the candidate each keep a
separate pair of fresh and incremental watches for each workload. An
untimed seed precedes twelve timed edits per workload. The three workers
rotate through all six process orders twice. The lowering order alternates.
Each worker completes all four pairs before the next worker starts.

| Workload | Change | Client |
| --- | --- | --- |
| `shared_comment` | New comment on the exported function's source file | Fresh Python process using the generated binding |
| `shared_body` | New integer added to the library result | Same binding in a fresh process |
| `foreign_object` | Replacement C object with a new return value | Relinked native executable |
| `foreign_body` | New Crank argument to a fixed C function | Rebuilt native executable |

The clock starts just before writing a Crank edit. For a provider-only
replacement it starts after compiling the new object, before reporting
the changed path to the watch. Each row records emission, publication,
launch and completion. `save_to_launch_ms` ends when the parent regains
control after starting the client process. This timestamp cannot identify
the first guest instruction. For a shared image the client is Python,
so use `save_to_running_ms` for the complete cost through importing the
binding, loading and calling the image, printing the answer and exiting.

Every pair checks the output, diagnostics, generated C, public files and
build receipts. The foreign receipt must identify the object on disk.
The [reader](../../tools/bench/watch_pairs.py) rejects different source
bytes, providers, edit order or candidate control identity, missing samples
and out-of-order milestones. To review a downloaded artifact offline, run
`python tools/bench/watch_pairs.py --read linked-pairs.json`. Read the
paired candidate/base median alongside the control/candidate range.
A difference inside that range is inconclusive. The historical #527
profiles above cannot supply these measurements.

## Interleaved native saves

The [#501 run](https://github.com/CristianNichifor/crank-lang/actions/runs/52876199714)
used a Xeon Platinum 8573C, Python 3.14.0 and Clang 18.1.3. All five timed
edits reused seven of eight objects under each lowering on each revision.
The candidate ran first and the base ran later. Fresh save-to-running medians
were 130.53 ms on the base and 265.50 ms on the candidate. Incremental medians
were 127.04 and 182.87 ms. The candidate's fresh samples ranged from 148.30
to 528.52 ms, compared with 128.12 to 133.41 ms on the base.

One separate instrumented save per lowering gave the following observations.
Publication here combines cache publication and installation. Link overhead
subtracts elapsed driver time from the enclosing link stage.

| Lowering | Wall ms, base → candidate | Publication ms | Link overhead ms |
| --- | ---: | ---: | ---: |
| Fresh | 128.95 → 218.89 | 3.94 → 84.73 | 2.43 → 3.44 |
| Incremental | 126.73 → 199.51 | 3.96 → 48.54 | 2.37 → 3.15 |

The largest difference in these two saves occurred during publication.
Additional time varied even before C emission. A transient host delay is
plausible. This schedule cannot isolate a revision effect or attribute the
five timed samples to individual stages. Separately, a shared-library comment
edit went from one link driver call to zero on both lowering paths. A changed
body and a replaced foreign object still required one call each.

Select `watch_pairs` on the [watch and editor workflow](../../.github/workflows/watch-editor-evidence.yml)
to run only the [interleaved comparison](../../tools/bench/watch_pairs.py).
By default it compares the selected revision with its first parent.
`watch_candidate` and `watch_base` accept full ancestor commit IDs. To
compare #501 with #500, set `watch_candidate` to
`e69a3424dab24b4c66a3bd2575a0258e101660de` and leave `watch_base` empty.
Select `include_arm64` to request both hosts. Compare each host separately.

Three independent processes run the base compiler and two copies of the
candidate. Each has private source and output folders, a fresh-lowering watch
and an incremental watch. Each process checks the generated inputs and
answers using the same harness. After a seed build, twelve edits rotate
through all six process orders twice. The order of lowering alternates.
The coordinator waits outside the clocks and lets one process run each
pair before starting the next. A thirteenth edit records component timings
after all timed saves finish.

`watch-pairs.json` holds the revisions, source hashes, process order, raw
milestones and separate profiles. The summary shows median times to C,
publication and execution. It also shows median candidate/base ratios paired
by edit, with the range of control/candidate ratios for those same edits.
Treat differences within that observed spread as unresolved. A repeat on
another host is needed before attributing a timing change to the compiler.

To revisit a saved run without compiling or timing anything, run
`python tools/bench/watch_pairs.py --read watch-pairs.json`. The reader
checks the two distinct revision IDs and the candidate control, host and
tool metadata, generated source hashes, process and lowering order, parity
counts and complete uninstrumented timing rows. New paired reports also
record the watch command flags and rechecked revision for each process.
The reader marks flags as unrecorded in older v1 artifacts. It checks consistency within each
report and does not authenticate the recorded checkout.

### Matched rerun of #501 against #500

The [December 31 replay](https://github.com/CristianNichifor/crank-lang/actions/runs/52897239832)
compared `39e4dd1ad` (#500) with `e69a3424d` (#501) and a second process
running #501. Both hosts used Python 3.14.0 and Clang 18.1.3. Each of the
twelve edits reused seven of eight objects on every path. These body edits
measure saves that still need a link. The comment-only case above exercises
a different path.

Times below are medians in milliseconds, ordered base → candidate → control.
The last two columns use save-to-running ratios for individual edits.
The median of paired ratios can differ from the ratio of medians.

| Host | Lowering | Save to publication | Save to running | Candidate/base median | Control/candidate range |
| --- | --- | ---: | ---: | ---: | ---: |
| x64 EPYC 7763 | Fresh | 163.59 → 163.60 → 162.99 | 164.53 → 164.55 → 163.94 | 0.997× | 0.687–1.197× |
| x64 EPYC 7763 | Incremental | 160.44 → 160.25 → 159.69 | 161.34 → 161.18 → 160.61 | 1.007× | 0.475–1.170× |
| ARM64 Neoverse-N2 | Fresh | 132.13 → 132.54 → 132.22 | 133.13 → 133.43 → 133.16 | 1.008× | 0.949–1.025× |
| ARM64 Neoverse-N2 | Incremental | 130.03 → 130.20 → 131.43 | 131.05 → 131.15 → 132.33 | 1.002× | 0.382–1.101× |

The earlier large median slowdown did not recur on these hosts. All four
paired medians fell within the observed same-revision range. Individual
incremental candidate saves still reached 501.66 ms on x64 and 336.04 ms
on ARM64. Twelve samples cannot establish tail latency or rule out a small
regression. The earlier x64 run used a different processor.

In the separate attribution saves, each process invoked the link driver
once per lowering. Cache publication plus installation took 2.38–3.21 ms
across the twelve observations. Link overhead outside the driver was
0.64–0.81 ms higher for the candidate than the base across the four
host and lowering combinations. Repeat that stage measurement before
changing link validation. These profiles cannot explain a particular
timed outlier.

## C records in a linked watch

On hosted Linux, `--watch --watch-compiler incremental` can keep an
entry that declares both a C function and the C records it exchanges
with that function. The function can take or return a record by value
and take ordinary or mutable slices of records. Fields can include
fixed arrays and other value records declared in the same entry.

Discovery checks that each required layout is visible in the entry.
The join checks the defining module and original C field types again.
Opaque records, pointers, layouts from a dependency and callbacks still
use whole-program checking. The ordinary backend validates the linked
inputs each round.

[Record import tests](../../tests/test_watch_record_imports.py) compare
the joined IR and C bundle with fresh compilation through a field change,
a symbol rename and a reversal. The native test checks the generated
import header and running program after an edit, a rejected signature
and repair. The scalar timing samples below do not measure this path.

## Editor comparison on the same runner

The [watch and editor workflow](../../.github/workflows/watch-editor-evidence.yml)
runs five paired saves on a generated workload and then five rounds per
project on copies of formatter, build_tool and KV. It runs when its drivers
change or on manual dispatch. The artifact includes the host, commit, raw
watch samples and editor results. Timing has no pass threshold.

Set `include_arm64` on a manual run to compare the selected revision with
its first parent on both Linux x64 and ARM64. Each runner replays the
same applications on both compilers. Compare revisions within a runner.
The summary counts how many of five fresh sessions deliver undo diagnostics
within 75 ms, excluding the following navigation. Artifacts identify the
architecture and include both revisions. Default manual runs measure only
the selected revision on x64. Pull requests compare with the base on x64.

For each project the editor moves an imported declaration, introduces a
syntax error and repairs the file. It closes the buffer after one more
invalid edit to test restoration from disk. Diagnostics, definitions and
references must match fresh analysis at each step. Timing starts at the
full-text change and ends at the edited file's diagnostic notification.
It excludes the separate navigation checks. With five samples the reported
nearest-rank p95 is the slowest sample in that category.

```sh
python3 tools/bench/benchmark_lsp.py --projects --samples 5 --output outputs/editor.json
```

## Initial hosted comparison

The [x64 run](https://github.com/CristianNichifor/crank-lang/actions/runs/52121830317)
on the PR merge tree `b9e9f1736` used Python 3.14.0 and Clang 18.1.3.
All six native build pairs agreed on the 143-line, three-worker workload.
These are milliseconds across five timed saves on a shared runner.

| Milestone | Fresh median (range) | Incremental median (range) |
| --- | ---: | ---: |
| Generated C | 17.00 (16.88–17.01) | 14.30 (14.21–14.66) |
| Published | 100.02 (97.72–102.50) | 96.33 (95.98–97.87) |
| Executed | 100.61 (98.31–103.03) | 96.91 (96.52–98.46) |

Editor answers matched fresh analysis throughout. The first valid edit
accounted for the slowest sample in all three projects. Later valid edits
fell between 20.9 and 51.1 ms across the projects.

| Project | Valid median / p95 ms | Invalid median / p95 ms | Repair median / p95 ms |
| --- | ---: | ---: | ---: |
| Formatter | 21.3 / 1572.3 | 11.2 / 12.5 | 20.7 / 21.4 |
| Build tool | 51.0 / 1244.6 | 6.9 / 7.4 | 51.2 / 51.7 |
| KV | 25.8 / 627.5 | 5.4 / 5.7 | 25.9 / 26.1 |

## First and later editor requests in #389

The [x86-64 comparison](https://github.com/CristianNichifor/crank-lang/actions/runs/52131080860)
ran the same driver against the candidate merge tree (`7ba070501`) and
then the base (`a18a3f989`) with Python 3.14.0. Both servers matched fresh
diagnostics and navigation for all three projects, including invalid edits,
repair and close. Each pair below gives **base / candidate** in milliseconds.
Open includes both documents. Navigation times include definition and
references. Each first request has one sample per revision. Later valid
edits have four.

| Project | Open | Navigation after open | First valid edit | Navigation after first edit | Later valid median |
| --- | ---: | ---: | ---: | ---: | ---: |
| Formatter | 3294.8 / 3306.0 | 3655.2 / 3662.1 | 2186.0 / 2209.5 | 2835.2 / 3072.7 | 19.7 / 21.4 |
| Build tool | 2429.2 / 2344.7 | 577.2 / 534.9 | 1478.8 / 1351.9 | 1217.8 / 1203.6 | 46.0 / 47.6 |
| KV | 1245.7 / 1242.1 | 99.5 / 91.5 | 667.9 / 667.8 | 674.9 / 732.4 | 24.3 / 24.9 |

The server now checks the syntax of the edited buffers once when several
importers need new stores. The [importer regression](../../tests/test_lsp_dependencies.py)
counts that work. The timing comparison shows mixed first-edit results and
slightly higher later medians in all three projects. It cannot establish a
general speedup. Opening the formatter and navigating after its first edit
each took over three seconds on the candidate. Profile those operations
separately before changing when the server creates a store.

## Navigation after workspace resolution changes in #391

The [x86-64 comparison](https://github.com/CristianNichifor/crank-lang/actions/runs/52136241996)
ran the candidate (`ae82a0328`) first, then the base (`567255f57`). Both
servers matched fresh diagnostics, definitions and references. The candidate
rechecks the paths selected by imports before reusing a workspace scan.
The [resolution tests](../../tests/test_lsp_workspace_resolution.py) cover
new competing providers and symlink changes. The [dependency tests](../../tests/test_lsp_dependencies.py)
also change a collection root and check rename against a fresh server.

Each cell shows base / candidate time in milliseconds for definition and
references together. First means one request pair. Later medians cover
four pairs per project, following valid edits.

| Project | First navigation after opening | First after valid edit | Later median |
| --- | ---: | ---: | ---: |
| Formatter | 5364.4 / 5155.7 | 4312.6 / 4157.1 | 2621.7 / 2683.0 |
| Build tool | 898.9 / 919.0 | 1727.8 / 1735.2 | 244.0 / 221.0 |
| KV | 161.3 / 186.1 | 931.7 / 1215.0 | 250.6 / 302.3 |

Later navigation took longer for KV and the formatter and less time for
the build tool. This run combines workspace scanning, analysis and index
lookups. It cannot isolate the cost of checking import paths. Measure each
part before changing cache reuse. Use the paired base on the same runner
for comparison, since the base timings also vary between runs.

## Where navigation time goes in #392

The [x86-64 Linux run](https://github.com/CristianNichifor/crank-lang/actions/runs/52138946021)
compared the candidate (`8957f55be`) with #391 (`6ca006383`). Both matched
fresh editor answers. The [workspace lookup tests](../../tests/test_lsp_workspace_lookup.py)
verify that a scan reads a shared dependency once in the tested ordering
and validates a symlinked importer once during rename. Later navigation
medians in milliseconds were similar on the same runner.

| Project | Base | Candidate |
| --- | ---: | ---: |
| Formatter | 2,205.0 | 2,215.5 |
| Build tool | 186.8 | 189.3 |
| KV | 261.5 | 262.3 |

The separate [navigation profiler](../../tools/bench/profile_lsp_navigation.py)
runs the server in process. It opens both documents and moves the imported
declaration down one line per valid edit. Each sample asks for the definition
before finding references. The run excludes transport, the preceding edit
notification and the invalid edits in the paired comparison above. The
two experiments have different workloads.

```sh
python3 tools/bench/profile_lsp_navigation.py --output outputs/lsp-navigation.json
```

These are medians of the three edits after the first. Times are milliseconds.
Analysis counts and time refer to whole analyses during the reference scan.
Scan time excludes those calls. Remaining time includes any deferred editor
work during the request. Columns are independent medians.

| Project | Definition | References | Analyses | Analysis time | Scan time | Remaining reference time |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Formatter | 22.9 | 2,424.2 | 1 | 2,383.6 | 25.7 | 15.1 |
| Build tool | 39.1 | 32.9 | 0 | 0.0 | 1.9 | 31.0 |
| KV | 24.3 | 193.8 | 1 | 172.4 | 3.3 | 17.9 |

The formatter spends most of its reference time reanalyzing an unopened
entry. [Formatter checks](../../applications/formatter/checks.crk) import
the edited options module and call `options.parse`. Measure that entry
directly before changing reuse. The #392 profile counted calls without recording
their filenames. Any reuse must still track changed imports, source positions
and unsaved buffers.


## Comparing workspace entries

On pull requests that run the editor comparison, CI replays the same
navigation driver and project edits on both revisions. Each request in
`navigation.json` and `navigation-base.json` records whole analysis counts
and wall time by workspace entry. The summary shows up to three entries
per request in descending time order. Timing is informational. A change to
any definition or reference path or range fails the comparison, including
a reference that disappears from an unopened importer.

To check another run, pass `--compare path/to/navigation.json` to the
profiler. Use the same driver on both revisions. Paths in the results
are relative to each temporary project, so the two checkouts can live
in different directories.

## Unopened importers in #394

The [per-entry run](https://github.com/CristianNichifor/crank-lang/actions/runs/52143961135)
identified `checks.crk` in the formatter project. Across three later edits,
the median reference request took 2,225 ms, including 2,154 ms analyzing
that file. In KV, analyzing its own `checks.crk` took 171 ms of 197 ms.
The build tool needed no whole workspace analysis. All 30 definition and
reference requests matched the base revision by path and range.

The profiler now counts attempts to reuse a module index and how often
it answers. Time spent on a whole-program fallback counts only toward
whole analysis. A final request pair repeats the last lookup without
an edit to measure the cost of checking an unchanged importer.

## Cost of the first importer check in #395

The [paired run](https://github.com/CristianNichifor/crank-lang/actions/runs/52146243441)
compared the same 36 navigation requests on both revisions. Every path and
range matched. Each cell below shows reference time on the base followed
by time with one importer store, in milliseconds. The four-edit total
includes the first edit and three later edits. It excludes opening and
the final request without an edit.

| Project | First edit | Later median | Four-edit total | Unchanged |
| --- | ---: | ---: | ---: | ---: |
| Formatter | 2,657 → 3,709 | 2,526 → 92 | 10,161 → 3,986 | 44 → 74 |
| KV | 293 → 350 | 223 → 67 | 945 → 555 | 3 → 8 |
| Build tool | 233 → 234 | 42 → 41 | 356 → 356 | 6 → 6 |

The formatter and KV each started one store on the first edit. In both
projects, cumulative reference time fell below the base by the second
edit. The build tool never used the store. A user making just one edit
paid the setup cost, and checking an unchanged importer also took longer.
These timings describe one runner and one sequence of valid edits.

## Initial importer work and retained allocations in #396

The [instrumented run](https://github.com/CristianNichifor/crank-lang/actions/runs/52149067406)
split the formatter's first importer check into 348 ms of setup, 1,816 ms
of checking and 1,370 ms of indexing. It checked 35 modules initially, one
on each later edit and zero on an unchanged request. Building the index
can check a module a second time to collect locations. The recheck count
covers the module store only.

A separate replay on that revision compared the default store limit with
the importer store disabled. Each mode used a fresh Python process.
The table shows live allocations tracked by Python after collection, in
MiB. The driver is included. Closing the edited document leaves the main
entry open. Both projects released the importer store on close.

| Project | Four edits, disabled | Four edits, enabled | Closed, disabled | Closed, enabled |
| --- | ---: | ---: | ---: | ---: |
| Formatter | 109.40 | 100.31 | 108.09 | 85.59 |
| KV | 23.26 | 22.60 | 21.69 | 19.41 |

The measurements do not cover process RSS, peak memory or long sessions.
See `reference-memory.json` in the workflow artifact for every sample.

## Opening a project and making the first edit in #434

The [#434 replay](https://github.com/CristianNichifor/crank-lang/actions/runs/52366024240)
timed diagnostics and navigation separately. These totals use the first
valid edit after opening the entry and its dependency. They exclude process
startup and include definition and reference requests at both stages.

| Project | Open ms | First edit ms | Combined ms | Median later valid edit ms |
| --- | ---: | ---: | ---: | ---: |
| Formatter | 2,703 | 3,671 | 6,374 | 210 |
| Build tool | 1,188 | 1,802 | 2,989 | 149 |
| KV | 734 | 1,188 | 1,921 | 134 |

Each value is rounded independently. In a separate instrumented replay,
the formatter spent 1,552 of 1,612 ms on the first edited reference request
checking and indexing the unopened importer. It checked 35 modules for that
importer and only one on the next edit. Compare the combined time as well
as each stage to spot costs that shift to opening the project. Check
retained allocations separately. The timing samples on a shared runner
do not establish a general latency bound.

## Editing before navigation in #453

The [#453 replay](https://github.com/CristianNichifor/crank-lang/actions/runs/52454493960)
opened the entry and one import, changed a string literal in the import,
then requested its definition and references. All three projects matched
fresh analysis. Each cell shows base → candidate in milliseconds, rounded
independently. Opening includes both documents through diagnostics.

| Project | Open | Edit to diagnostics | Navigation | Total |
| --- | ---: | ---: | ---: | ---: |
| Formatter | 1,923 → 1,688 | 1,601 → 136 | 1,462 → 958 | 4,987 → 2,783 |
| Build tool | 1,460 → 1,384 | 1,130 → 143 | 898 → 861 | 3,487 → 2,388 |
| KV | 845 → 753 | 599 → 83 | 594 → 571 | 2,038 → 1,407 |

In the workflow artifact, look under `projects.<name>.semantic_before_navigation`
in `editor-base.json` and `editor.json`. The current driver also splits
`navigation_ms` into `definition_ms` and `references_ms`. Definition runs
first and can warm references. Each revision ran this sequence once, so
the results cannot establish run-to-run variability.

The separate `opener.json` profile switches initial module reuse off and
on **within the candidate revision**. For the formatter, definition took
850 → 62 ms and references took 103 → 914 ms. This in-process profile
excludes transport. Use its combined time to see when work moves between
requests.

## First request after a literal edit in #456

The [#456 replay](https://github.com/CristianNichifor/crank-lang/actions/runs/52464278231)
measured one definition followed by one references request over stdio.
Definition got faster and references took longer on all three projects.
Combined navigation time fell by less than the definition time alone suggests.
Each cell shows base → candidate milliseconds, rounded independently.

| Project | Definition | References | Combined navigation |
| --- | ---: | ---: | ---: |
| Formatter | 663 → 129 | 209 → 671 | 871 → 800 |
| Build tool | 611 → 150 | 338 → 552 | 948 → 702 |
| KV | 343 → 68 | 227 → 402 | 569 → 470 |

Two separate formatter profiles in `projects.formatter.cold_profile` help
interpret the client timings in `semantic_before_navigation`.

- The in-process profile called the handlers directly, skipping transport
  and the server's idle loop. Definition took 45 → 44 ms with one index
  recheck on each revision. References triggered 49 rechecks on each.
- The instrumented `stdio` replay measured a 685 → 104 ms client wait for
  definition. Index rechecks inside that handler fell from 43 to one.
  On the candidate, garbage collection during idle time overlapped 71 ms
  of the wait and the handler took 32 ms. These are single observations.

## References-first profiling in #457

With `--projects --semantic-edit --profile-formatter`, the
[driver](../../tools/bench/benchmark_lsp.py) adds a fresh formatter process
for `cold_profile.stdio_references_first`. It requests references before
definition and checks both answers and diagnostics against fresh analysis.
The paired latency samples still run definition first. The profiles trace
only the first query. Use `during_request_ms` for overlap with the client
wait. Nested timers are inclusive. `repeat_passes` counts module checks
and index rechecks beyond the first per file across edit, idle and query.
Different importers can legitimately check the same file.

## Repeating references before definition

The editor workflow runs the same literal edit on five fresh servers per
project and revision with references first. Each server checks diagnostics
and both navigation answers against fresh analysis. The JSON keeps the
first session in `semantic_references_first` and the others in
`references_first_repeats`. The table takes the median of each column.
For the combined column it adds open, edit and navigation times within
each session before taking the median. Compare that column alongside
the individual requests to catch work moving between them.

## Follow-up edit and native build attribution

The references-first replay immediately restores the original literal after
the first navigation pair. It records `undo_edit_ms` through the restored
diagnostics and `undo_navigation_ms` for the next pair. Both versions
must match fresh answers. Combine the two edit times and two navigation
times within each session before taking the median. Compare the total
alongside first navigation to detect a collection pause shifted to the next
edit. The total excludes opening and shutdown.

The hosted native replay records one extra save in `profiled_edit` after
the timed pairs. It records calls and inclusive nanoseconds for native
tool identity, dependency discovery, object validation and compilation,
linking, cache publication, installation and receipts. Recovery saves also
record these stages. Some intervals overlap or run inside the object build.
Compare a stage across revisions without adding it to its parent.

## First editor feedback and warm reopening

The hosted `editor-pairs.json` artifact (`crank.editor-pairs.v3`) rotates
base, candidate and an independent candidate control on one runner. Each
arm starts six fresh servers per project for each of two modes. In the
requested mode the client asks every revision
for `experimental.crankSyntaxDiagnostics`. Candidate and control must
negotiate it. If the base lacks the capability, its first response is
the full publication. Each session records `syntax_preview`, and the
summary identifies the response source for each arm.

| Starting event | First response | Full diagnostics |
| --- | --- | --- |
| Open entry after initialization | `first_entry_ms` | `open_entry_ms` |
| Open import after entry diagnostics | `first_import_ms` | `open_import_ms` |
| Reopen import on the same server | `first_reopen_ms` | `reopen_ms` |

Both columns start when the client sends the same open notification.
Each preview must match the URI and document version and report clean
syntax. A clean preview still leaves semantic checking outstanding. Use
`open_ms` for full opening of both files and compare the existing total
through edit and navigation to detect work deferred until a later request.

After undo, the client leaves the entry open, closes the import and checks
both navigation answers to drain close notifications. It then reopens the
original import at version 4. The warm interval excludes close and its
navigation checks. `reopen_navigation_ms` measures references and definition
after full publication. Diagnostics and both answers must match fresh
analysis after reopening. Compare the warm import with the initial import
within the same session, keeping in mind that the entry remains loaded.

### Isolating preview cost

Each revision and its control run adjacent ordinary and preview-requesting
sessions using the same workspace and fresh oracle. The first mode reverses
every round. The ordinary client omits the experimental capability. Both
modes check full diagnostics, edits, undo, close, reopen and navigation.
`rounds` and `summary` retain the requested-mode results. Compare them with
`ordinary_rounds` and `ordinary_summary`. The two sides of each pair share
a round number and arm. `mode_order` records which ran first.

`requested_over_ordinary` takes the median of within-pair differences in
milliseconds and ratios. Check ordinary candidate/base and both control
ranges for unrelated changes. A revision ignoring the capability supplies
no preview. Nearest-rank p95 with six samples is the slowest observation.

The workflow also passes `--profile-open` to `tools/bench/editor_pairs.py`.
Separate instrumented sessions run each mode on the base and candidate
for all three projects. In `profiles`, each trace has three `opens` rows
with discovery, indexing and per-module check and lowering costs. The
`inputs` rows cover individual message handlers, including the navigation
requests that validate disk state. Each handler records these observations.

- `files` counts parser runs and freshness probes per file. Disk reads and
  stats count attempts inside freshness probes, excluding loader reads.
- `stores` lists rechecked and reused modules after each store checks its graph.
- `timings` includes the server preview and freshness operations. These
  inclusive times can overlap each other and the per-module trace.
- `total_ms` measures the handler. `following_idle` records the next idle
  pass separately, including collection, quiet waits and deferred analyses.
  A collection after the close barrier can delay the next opening. Do not
  add the entire idle period to its response time.

Use the instrumented sessions for attribution only. The paired wall times
come from independent processes with all profiling hooks disabled.

### Matched editor results for #578

[Hosted x64 run 53211560269](https://github.com/CristianNichifor/crank-lang/actions/runs/53211560269)
compared `be6d820c5` with `9570e1675` over six rounds per mode. Full opening
includes entry and import. The control repeats the candidate independently.
Times are medians in milliseconds. Ratios and preview cost use paired samples
before taking the median.

| Project | Ordinary base → candidate | Ordinary control | Candidate/base | Control/candidate range | Candidate preview cost on full opening |
| --- | ---: | ---: | ---: | ---: | ---: |
| Formatter | 1533.57 → 1471.03 | 1476.48 | 0.974 | 0.949–1.047 | +7.68 |
| Build tool | 1120.61 → 1120.72 | 1144.32 | 0.999 | 0.976–1.049 | +5.57 |
| KV | 669.82 → 672.91 | 656.09 | 1.004 | 0.932–1.080 | −1.58 |

Every ordinary opening ratio lies inside the control range, including
through first navigation. The build tool's earlier increase on #574 used
a different base. This run leaves its cause unresolved. All three projects
still exceed 500 ms. In the separate `opener.json` trial, enabling the
initial store reduced opening through navigation from 3968 to 1526 ms
for Formatter, 2978 to 1365 ms for Build tool and 1747 to 801 ms for KV.

In the ordinary candidate profiles, checking and lowering dominated the
entry handler. The largest module times include multiple phases.

| Project | Check / lower (ms) | Largest module (ms) | Freshness reads, base → candidate |
| --- | ---: | --- | ---: |
| Formatter | 600 / 570 | `syntax/constants.crk` (181) | 47 → 2 |
| Build tool | 568 / 467 | `main.crk` (132) | 47 → 2 |
| KV | 374 / 241 | `store.crk` (157) | 32 → 2 |

KV's preview-enabled warm reopen needs another sample. Its paired ratio
of 1.068 exceeded the observed control range of 0.810–1.046. In the separate
candidate profiles, collection after the close barrier took 234 ms for
Formatter and 69 ms for KV. The next syntax preview took about 0.07 ms
in both, with no parser runs. Build tool spent 0.10 ms waiting for input
instead. Those whole collections may overlap only part of the client wait.

Subsequent instrumented replays align `client_wait` with the server's
monotonic clock. The initialize row separates process launch through the
initialize reply (`launch_to_ready_ms`) from document opening. Each opening
records first and full feedback plus time before the handler began. Only
the portion of the previous handler and idle pass overlapping that wait
counts. `idle_collect_ms`, `idle_finish_analyses_ms` and `idle_quiet_ms`
are inclusive parts of `idle_ms`. Inspect the two following navigation
requests and shutdown for displaced work. Reopening an import still uses
a live server and does not measure restoration across processes.

The same entry profiles charged 31.4 ms, 33.5 ms and 50.2 ms respectively
to function blocks in those three modules. Subsequent checker changes keep
the resolved declaration through storage classification. The nested
`Box(Pair)` fixture in `tests/test_checker_storage_work.py` has three
distinct records, including a repeated leaf. Ten queries now require one
storage traversal and three declaration resolutions, down from nine
resolutions on the first traversal. The tests also exercise generic binder
changes and repeat diagnostics after a capability lookup. These counts
establish less work on the fixture. The effect on opening times still
needs a hosted comparison.

### Warm reopening and collection overlap in #585

[Hosted x64 run 53230752583](https://github.com/CristianNichifor/crank-lang/actions/runs/53230752583)
compared `fdbce8625` with `12d85fe38` on a single runner. These are
ordinary-client medians in milliseconds across six rounds. Cold opening
ends after both full publications. Warm reopening repeats only the import
with the entry still active. Ratios divide candidate by base within each
round before taking the median. Control repeats the candidate.

| Project | Cold base → candidate | Cold control | Warm base → candidate | Warm control | Warm ratio | Control/candidate range | Navigation after reopen, base → candidate |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Formatter | 1732.84 → 1701.23 | 1727.89 | 175.79 → 17.37 | 17.66 | 0.100 | 0.950–1.048 | 17.00 → 15.90 |
| Build tool | 1341.47 → 1328.50 | 1318.73 | 35.22 → 34.55 | 34.60 | 0.980 | 0.987–1.018 | 100.76 → 100.39 |
| KV | 769.88 → 760.50 | 762.44 | 44.90 → 18.36 | 18.23 | 0.411 | 0.906–1.001 | 11.41 → 11.46 |

The preview-enabled sessions also showed large reductions for Formatter
(176.69 → 17.48 ms) and KV (44.98 → 18.30 ms). Build tool reopened in
35.45 → 34.57 ms. Cold opening still exceeds 500 ms in all three projects.

Separate instrumented ordinary sessions measured the intersection of idle
garbage collection with each client wait. Each cell gives base → candidate
milliseconds. These are single traces and cannot be subtracted from the
medians above.

| Project | Reopen | Following references | Following definition | Shutdown |
| --- | ---: | ---: | ---: | ---: |
| Formatter | 173.36 → 0 | 0 → 0 | 0 → 0 | 177.32 → 169.21 |
| Build tool | 0 → 0 | 47.79 → 49.09 | 0 → 0 | 0 → 0 |
| KV | 30.39 → 0 | 0 → 0 | 0 → 0 | 31.40 → 35.35 |

Formatter and KV removed the overlap at reopen without introducing one
during the next two lookups. Collection still overlaps shutdown in both.
Build tool already had no overlap at reopen. Its first references request
still waited for collection.

### Separating declaration checks from lowering

In #585's ordinary candidate profiles, checking and lowering consumed
675/632 ms for Formatter, 714/573 ms for Build tool and 421/262 ms for KV.
To locate repeated work, subsequent `--profile-open` runs add an ordinary
server per revision and project for the [cold module profile](../../tools/bench/profile_lsp_modules.py).
Only the first entry opening installs these hooks. The session still
checks edits, undo, closing, reopening and navigation against fresh answers.

`cold_modules` groups rows by consuming module. Each method records calls
and exclusive `ms` after removing traced descendants. `inclusive_ms` keeps
nested calls and can count recursive work more than once. `other_ms` holds
the unassigned module time. Type validity, capability, buffer element and
generic data queries inside a function block stay with that block.
`lower/` distinguishes checker work nested in lowering. Specialization,
function copying, origins and arena provenance also break down calls and
exclusive time by source location. Multiple instances can share a location.
Compare counts and time across revisions within this separate replay.
High-frequency timers add overhead and never run in latency samples.

Two deterministic checks accompany the next replay. Each module imports
the error enums that builtins may need. For three distinct variants with
no payload, sharing the declaration scan with the cycle, view and
constructor checks reduces variant visits from 15 to 3 for an error enum
and from 12 to 3 for an ordinary enum. Mixed and duplicate declarations
retain their original diagnostic path. The call-origin fixture with 32
single-slice calls avoids 64 temporary sets and 32 projection lookups.
These counts describe the fixtures. The effect on project latency remains
to be measured.

### First-open costs on #588

[Hosted x64 run 53238890165](https://github.com/CristianNichifor/crank-lang/actions/runs/53238890165)
compared `5965c4b33` with `7f3962130` across six paired rounds per mode.
Times below are ordinary-session medians in milliseconds. Each ratio is
the median of paired ratios. The control repeats the candidate independently.

| Project | Open base → candidate | Control | Candidate/base | Control/candidate range | Candidate navigation | Reopen | Undo |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Formatter | 1550.69 → 1537.89 | 1552.66 | 1.009 | 0.940–1.075 | 44.61 | 15.61 | 18.24 |
| Build tool | 1148.41 → 1159.76 | 1163.82 | 0.988 | 0.957–1.055 | 61.21 | 29.65 | 48.76 |
| KV | 667.59 → 672.63 | 661.48 | 1.012 | 0.952–1.075 | 42.91 | 16.83 | 27.00 |

Every opening ratio fell inside the corresponding control range. All 18
ordinary candidate opens missed 500 ms. Requested syntax previews reached
the entry in 2.30, 6.14 and 5.01 ms respectively. They answer a smaller
question and do not establish complete diagnostic latency.

The separate candidate module profiles show where the compiler spent
time. The first four method columns are exclusive milliseconds. Lowerer
excludes instrumented descendants and includes several uninstrumented
passes. The last column groups work by module and overlaps those columns.

| Project | Modules | Lowerer._lower | Checker.block | Checker.check_program | ModuleLoader.visit | All bundled / common paths (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Formatter | 46 | 436.8 | 287.1 | 161.3 | 104.0 | 407.4 / 370.4 |
| Build tool | 46 | 293.0 | 286.6 | 107.6 | 69.9 | 693.6 / 401.6 |
| KV | 31 | 159.4 | 169.0 | 87.7 | 37.5 | 396.3 / 363.8 |

Source checking called the new unit-variant scan 383, 322 and 193 times.
Including concrete checking, the scan itself accounted for at most 3.7 ms
per project. Origin analysis visited 628, 564 and 365 distinct pairs of
source position and consuming module in 628, 581 and 368 calls. The same
source position can stand for different type arguments. This offers
little evidence for caching those calls by source location.

The larger opportunity is preparing bundled library summaries once.
Twenty-four bundled paths occur in all three projects, led by `core:dir`,
`core:map`, `core:fs` and `core:bytes`. Common-path time sums each matching
module's exclusive methods and unassigned time once. It is an upper bound
on work to investigate. Fresh discovery, source validation, reading
summaries and attaching navigation would still cost time.

The next hosted profile records a `bundle` row for each captured bundled
module known at discovery. `matching` counts the complete shared dependency
closure with equal source digest, module name, permission mode, import
targets and ordered dependencies. `stable_slots` also requires the same
module number throughout that closure. Compare both before deciding whether
relocation is worth pursuing. The compiler does not consume these profile
rows. Any future prepared library trial must still validate fresh inputs,
fall back on any mismatch, and compare diagnostics and navigation against
fresh compilation. Keep the [same-project restart trial](../internals/editor-restart.md)
separate from a first-ever project open.

### Bundled overlap on #590

[Hosted x64 run 53243729033](https://github.com/CristianNichifor/crank-lang/actions/runs/53243729033)
compared `6d3ef4c2b` with `1ec8e9657` over six rounds per mode. Ordinary
opening times are medians in milliseconds. Each candidate/base ratio is
the median of paired ratios. The control repeats the candidate independently.

| Project | Open base → candidate | Control | Candidate/base | Control/candidate range | Candidate navigation | Reopen | Undo |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Formatter | 1310.68 → 1300.14 | 1301.31 | 0.990 | 0.995–1.019 | 44.64 | 15.25 | 18.30 |
| Build tool | 1087.05 → 1089.40 | 1084.96 | 0.998 | 0.988–1.007 | 64.64 | 31.27 | 50.69 |
| KV | 650.05 → 647.19 | 644.24 | 0.998 | 0.977–1.010 | 42.95 | 16.75 | 26.88 |

Formatter was just outside the control range. All 18 ordinary candidate
opens exceeded the 500 ms target. The following separate profiles sum
exclusive work once per module in the shared closure.

| Common to all three projects | Modules | Formatter base → candidate (ms) | Build tool (ms) | KV (ms) |
| --- | ---: | ---: | ---: | ---: |
| Matching inputs and dependency closure | 16 | 176.4 → 174.8 | 166.0 → 166.4 | 168.1 → 167.0 |
| Also matching module numbers | 0 | 0 → 0 | 0 → 0 | 0 → 0 |

Seventeen bundled paths had matching input metadata. The closure excludes
`core:binary` because `base:equal` lacked a matching capture in that table.
The 16 remaining paths include `core:bytes`, `core:map` and `core:mem`.
Pairwise overlap can differ from this three-way intersection. The profile
measures work available to investigate. It cannot predict elapsed savings.

### Isolated live editor slot trial

The [adapter](../../tools/bench/editor_slots.py) runs only under the
[paired trial](../../tools/bench/profile_lsp_slots.py). An ordinary server
never loads it. A first project supplies checked bundled modules. After a
second project's initial discovery validates inputs and pins, the adapter
tries to put eligible bundled files in the same numbered positions before
checking begins. The file table stays dense, entry zero stays fixed and
each path must retain its logical name. Out-of-range positions and missing
dependencies miss. A name conflict abandons the entire proposed permutation.
No checked declaration, donor ID or existing receiving store is renumbered.
The ordinary borrowing checks still decide which declarations can be used.

Run `python3 tools/bench/profile_lsp_slots.py --samples 3 --output slots.json`
on a benchmark host. The ordinary arm observes normal borrowing. Candidate
and control each enable alignment in independent processes. Count aligned
files separately from actual reuse, which includes already matching slots.
Require fresh diagnostic and navigation parity across edits, moved declarations,
errors, repair and donor queries. Compare opening through first navigation,
later requests and peak memory for displaced work. These are second-project
measurements in a live process. First-ever startup, process restart and
production numbering stay separate.

### Live second-project results on #592

[Hosted run 53252866497](https://github.com/CristianNichifor/crank-lang/actions/runs/53252866497)
tested `770f654a5` on Linux with Python 3.14.0. All 54 sessions matched
fresh diagnostics, definitions and references, including after edits,
moves, invalidation and repair. Each pair ran three rounds on each host,
with ordinary borrowing, alignment and an independent aligned control.
Times are medians in milliseconds. Ratios are medians of paired samples.
Through navigation includes opening the receiving entry and import
followed by definition and references.

| Host | Donor → recipient | Ordinary → aligned open | Control open | Open ratio | Ordinary → aligned through navigation | Ratio | Control/aligned range through navigation |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| x64 | KV → Formatter | 1885.50 → 1673.13 | 1672.75 | 0.885 | 2093.65 → 1861.83 | 0.888 | 1.000–1.033 |
| x64 | Formatter → Build tool | 1344.62 → 1162.37 | 1156.62 | 0.866 | 1619.11 → 1416.74 | 0.878 | 0.986–1.008 |
| x64 | Build tool → KV | 694.56 → 572.76 | 568.65 | 0.822 | 872.66 → 736.56 | 0.844 | 0.988–1.000 |
| ARM64 | KV → Formatter | 1518.57 → 1352.44 | 1356.61 | 0.901 | 1678.37 → 1496.40 | 0.899 | 0.958–1.011 |
| ARM64 | Formatter → Build tool | 1098.18 → 951.04 | 955.84 | 0.858 | 1297.13 → 1137.04 | 0.874 | 0.993–1.032 |
| ARM64 | Build tool → KV | 575.86 → 469.16 | 467.46 | 0.815 | 706.33 → 589.72 | 0.837 | 1.007–1.063 |

Both hosts reused 0 → 16 modules in each of the first two pairs and
5 → 13 in the last. Moving seven slots in the last pair also made a
dependent module eligible at its existing position. Median session peak
RSS fell by 2.5–5.6 MiB. All six opening and through-navigation ratios
were below their observed control ranges. Only KV on ARM64 met the
500 ms opening goal, in all three aligned rounds.

Build tool on x64 still took 262 ms for the first lookup pair. Its private
edit median rose from 68.7 to 70.0 ms. The raw samples show 93.8 → 92.9 ms
for moving a declaration and 38.9 → 39.0 ms for the subsequent lookup pair.
Future summaries include the move and each follow-up lookup pair so later
costs remain visible.

Keep alignment experimental. Repeat with the reverse project orders and
a longer sequence of opening, editing and closing projects before deciding
on adoption. These samples cover reuse inside one process. A first project
has no donor, so its cold-start cost remains open.
