# A private edit in 200 ms (design)

Status: partly built.

- Built: slices 1 (#315), 1b (#316), 3 (#322) and 4 (#323). Hosted Linux builds can opt into
  [incremental builds on save](../guides/compiler-guide.md#build-on-every-save). Edits of `crank check --watch` (#324) and of the language server (#327, #333)
  are answered from the module store.
- Not built: slice 5, the removal of the old sessions, and slice 2, whose prototype missed its bar.
  The KV store edit exceeded 200 ms in the [three-project check](../reports/private-edit-c-profile.md#three-project-check-after-377).

Agreed 2026-12-24. This continues slices F and G of [module
interfaces](module-interfaces-design.md). Original measurements are for commit 6ef25560. Those of the
prototype came after #311, which made the check cheaper.

**Recommendation.** Build the compiler session on the module store that `crank check --cache on`
already uses, and keep it in memory. An edit then checks, lowers and emits one module. Reduce the fixed
cost of an edit before keeping anything smaller than a module. Do not extend the per-function reuse of
today's sessions. The 200 ms goal is at risk for the most expensive edit measured, kv `store.crk` (section 5).

A *private edit* changes function bodies of one module and nothing that an importer can see.

## 1. What an edit costs today

One process, one edit at a time, AMD EPYC-Rome, Linux, Python 3.14.0, otherwise idle host. "Session" is
`CEmissionSession.emit`, from the edit to the C text. "Store" is `ModuleStore.check_modules` in a
process that stays alive: it checks, lowers and analyses, but keeps no lowered code and emits no C.

| Edit | Session, M instructions | Session, ms | Store, M instructions | Store, ms | Modules rechecked by the store |
| --- | ---: | ---: | ---: | ---: | ---: |
| kv, `main.crk` | 3,918 | 948 | 872-897 | 158-181 | 1 of 30 |
| kv, `store.crk` | 3,882 | 912 | 1,117-1,149 | 231-262 | 1 of 30 |
| kv, `commands.crk` | 3,825 | 942 | 186-189 | 39-40 | 1 of 30 |
| edit-reuse, four edits | 2,199-2,273 | 486-498 | 80-377 | 25-101 | 1 of 20 |
| generated, 5,000 lines | 2,927 | 546 | 355-356 | 71-77 | 1 of 10 |
| nothing changed | | | 21-56 | 9-12 | 0 |

Session figures are medians of three. Store figures are one edit and its way back, with timers in the
store, so they are slightly high. A separate run of the kv `store.crk` edit, nine times on one CPU, had a
median of 831 ms. Earlier reports said 550-600 ms; that was not seen again, and this design does
not rely on it.

Where those 831 ms go, by compiler phase (exclusive time, mean of four edits):

| Phase | ms | With one module at a time |
| --- | ---: | --- |
| First check of every body | 232 | the edited module |
| Arena provenance, origins, liveness, ownership and smaller analyses | 176 | the edited module |
| Specialization, lowering and the check after lowering | 136 | the edited module |
| C emission and backend setup | 117 | the edited module, and a program step |
| Import resolution and parsing | 76 | the edited module; the import graph is walked again |
| IR verification | 25 | the edited module |
| Compiler identity, manifest, reclaiming the last request, other | 58 | stays, in part |

The session walks the whole program in almost every phase. No single phase is large enough: removing
the largest one completely would still leave about 600 ms.

## 2. Why modules and not functions

| | One record per function, in today's sessions | One record per module, in the store |
| --- | --- | --- |
| Dependencies | must be recorded by every pass: a body check also asks for generic instances, creates closure copies and marks allocator use | the module gets interfaces, so it cannot read another module's body |
| Evidence | works for restricted functions only | built, used by `--cache on`, with random edit tests and `--cache verify` |
| Whole-program passes | still run on everything | run on one module |
| Measured | carrying more verdicts per function: 3.7% on kv, a loss of up to 2% on some edits | the table above |
| Weak point | many small keys | one large module costs its whole size |

The weak point is real: `store.crk` alone takes 231-262 ms. Its lowered code is:

| Edited module | Own functions | Copies of other modules' functions |
| --- | ---: | ---: |
| `store.crk` | 21, 30% of the nodes | 47, 70% |
| `main.crk` | 26, 80% | 54, 20% |
| `commands.crk` | 8, 91% | 5, 9% |

A second layer could keep those copies, inside the module's own record. As designed it gains too little
(section 4).

## 3. Layer 1: keep the lowered module

`CheckedModule` already holds what importers read. It also keeps:

| Part | Content | Read by |
| --- | --- | --- |
| Lowered functions | own functions, tests, and the instances this module asked for | program step |
| Requests | for each instance: generic declaration, type and constant arguments, first request in source order | program step |
| Program facts | records and layouts used, runtime features (arenas, files, tasks, float printing), exports, call edges | program step |
| C text | per function, with the types, constants and helpers it uses | program step |

The lowered code is frozen: a caller that wants to change it gets a copy.

**Program step.** It joins the modules in the order of a clean build:

1. Walk the modules in dependency order and take their functions.
2. Give each instance to its first request in that order; other modules' equal copies are dropped.
   Two copies with the same identity but different content are a compiler error.
3. Run what needs the whole program: permissions, recursion across modules, C symbols, call counts for
   single-call inlining, linkage, and the choice of runtime parts.
4. Assemble the C units. A module whose text and facts did not change keeps its unit unchanged, so
   Clang's object cache hits as well.

Names must not depend on the order of the edit. The store keeps a module's number for its lifetime,
and emitted C names already come from module paths, so C is compared byte for byte and IR after
renaming.

When a module keeps lowered code, it also tracks the source positions of
generic declarations it copied from other files. The parser supplies the
end token of each top-level function and record. A comment between two
declarations can move the second copy while leaving the first importer
unchanged. A cached parse without end positions conservatively extends each
span to the next declaration. Changes inside the span or to its start still
invalidate the copy. Normal import checks for traits, declarations and
inferred facts still apply.

[Position and reuse tests](../../tests/test_specialization_positions.py)
compare the joined program with fresh lowering and check diagnostics after
edits to captures, borrow origins and trait implementations. The unit of
reuse remains the whole unchanged importer.

## 4. Layer 2: keep copies inside an edited module (not built now)

A copy of another module's function depends on that function's declaration and body, the arguments, and
the facts of what it calls. It does not depend on the bodies of the module that asked for it. Key:

    generic declaration digest, arguments, digests of every declaration and fact its check read,
    compiler identity, check options

| Kept | Not kept |
| --- | --- |
| instances of generic functions, methods and default methods of other modules | copies made for closures: their body depends on the caller |
| their checked and lowered body, analysis results and C text | an instance whose arguments name a type declared in the edited module, unless that declaration is unchanged |

Measured on twelve private edits of kv and edit-reuse: all 139 copies in the rechecked modules had the same
lowered code before and after the edit, compared with bindings renumbered. The same comparison does find the edited
functions. So the copies could be reused; this does not show how much time that saves, nor that the key above is
complete.

`ModuleUnit` hands out every foreign declaration through `take`, so what an instance read can be recorded
in one place. If an instance reads anything that does not pass through it, layer 2 is not sound and stops
there; layer 1 does not depend on it.

**Measured with a prototype of slice 2**, for the check only, in M instructions:

| | Reuse off | Reuse on | Change |
| --- | ---: | ---: | ---: |
| kv, `store.crk` | 988.3 | 772.4 | -21.8% |
| kv, `main.crk` | 762.3 | 756.7 | -0.7% |
| kv, `commands.crk` | 176.7 | 174.0 | -1.5% |
| edit-reuse, `loop-constant` | 295.5 | 171.1 | -42.1% |
| edit-reuse, seven other edits | 53.0-243.1 | 51.7-242.7 | -4.2% to +1.3% |
| Cold check, kv | 4,313.3 | 4,352.5 | +0.91% |
| Cold check, edit-reuse | 2,342.8 | 2,377.5 | +1.48% |
| Memory held on kv after four edits, MB | 5.76 | 5.92 | +0.16 |

The bar was -40% on `store.crk`, and the stop line -20%. The cold check of edit-reuse is over its limit of
+1%. The answers were right: 1,976 corpus programs gave no difference, but their edits changed whitespace
only. In random edits of kv, 2 of 66 rechecks reused a copy.

Much of `store.crk` is outside the reach of the design. Closure copies are 25.0% of its lowered nodes, and
`map.append`, which returns a `mut` borrow, is 8.3%; both are excluded. About 27% of the recheck (sampled) is work on
the whole unit, not on one function. Estimated ceilings for this edit: about 33% as designed, roughly 40% with
closure copies, which need a key that also covers the caller's closure.

### Dependency check after #377

The current compiler does not satisfy the dependency condition for slice 2.
In `crank_lang/incremental/module_unit.py`, `ModuleUnit.discover` copies
declarations through `CheckedModule.take`. Two other inputs matter
when reusing a single instance.

- `ModuleUnit.check` passes inferred facts from `module.imported` to the checker
  separately. For example, KV inserts a `Place` through `map.set`. The generic
  `map.append` calls `utf8.validate`. A copy of the declaration alone does
  not record the imported facts used by subsequent analysis.
- KV passes a comparator to `sort_by.unstable`. Its body comes from
  `applications/kv/store.crk`. In `crank_lang/frontend/closures.py`, `_lift`
  resolves the captured `names` binding in the caller. Reusing the imported
  sort declaration alone cannot distinguish the two comparator directions
  in `tests/test_module_fixture_parity.py` or detect a missing capture.

Run `python3 -m tools.profiling.trace_kv_specialization` from the repository
root to observe these inputs on fresh module checks. The JSON report pairs
imported declarations with the arena summaries read by concrete instances.
It also records the caller's closure body, capture modes and resolved types
when available. Compare the baseline with an unrelated edit, reversed
comparator, missing capture and restored source. This probe covers those two
paths only. It does not record every input to specialization.

For a caller with imported copies, an incremental build can repeat the
selection of names without repeating the dependency walk. It checks the
caller's referenced names, the ordered dependency graph versions, the
named modules, task use and the implicit base trait decisions from the
original walk. It then takes new declaration copies and current facts.
The edited caller is checked and lowered again, including its captures.

Run `python3 -m tools.profiling.trace_kv_specialization --warm` to see which
KV edits reuse that selection. It compares each successful join to clean
lowering and a missing capture to fresh diagnostics. The JSON reports
counts of available declarations, selected names and concrete instances.
A selection hit says nothing about whether a checked instance could be
reused or how much time an edit saved.

The private edit benchmark with `--projects kv --emit-c --profile-bodies`
records `sort_by_trace` for the store edit and undo. The replay measures
template snapshots, cloning, instantiation and generated source checks
for `core:sort_by`. An instantiation reports whether it reused the body
walk. Each generated callback still gets fresh capture and ownership
checks. Clone and instantiation times can overlap the body checks, so
compare each operation separately. Use the unprofiled paired requests
to judge the effect on edit latency.

Whole-module checking compares imported facts via `facts_of` and rechecks
the changed caller. That comparison includes allocation roots, allocator
construction and unknown foreign calls. Even a function with only scalar
parameters and a scalar result can pass those effects on to its callers.
`tests/test_module_allocator_copies.py` changes the helper behind an imported
closure template, changes a local capture, breaks it and repairs it. It checks
the joined IR against fresh lowering after each successful edit.

Before reopening per-instance reuse,
show how a single instance records both imported facts and caller inputs,
including closure bodies, targets and captures. The [three-project measurements](../reports/private-edit-c-profile.md#three-project-check-after-377)
identify the expensive edit but do not prove that a narrower cache is valid.

## 5. Budget

### Hosted results for #521 and #524

Both runs passed the 240-request correctness schedule in every arm.
The separate sustained x64 KV replay measured checking through hosted C
for 18 `store.crk` edits and reversals. Retained memory is the peak of
traced Python allocations after any KV edit or reversal, measured separately.

| Run | Median ms | Range ms | Retained MB | x64 ≤200 ms | ARM64 ≤200 ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| [#521](https://github.com/CristianNichifor/crank-lang/actions/runs/52995146343) | 134.6 | 123.9–176.9 | 18.50 | 36/36 | 36/36 |
| [#524](https://github.com/CristianNichifor/crank-lang/actions/runs/53003707174) | 152.3 | 148.6–161.5 | 18.50 | 0/36 | 36/36 |

The last two columns count candidate requests on separate six-round
control runners. On #524's x64 control the base also missed all 36.
Candidate edit and undo medians were 223.7 and 226.6 ms. Paired store
changes on x64 (+0.93%) and ARM64 (−0.13%) fell within the respective
same-revision ranges. Comparing sustained jobs across hosts cannot
establish a regression. The 20 MB budget held. Sustained edits within
150 ms and cold overhead within 1% remain open.

In #524's paired KV edit replay, exclusive checking cost 45.1 ms, other
module request work 22.1 ms, C generation 19.1 ms and emitter setup
14.7 ms. Split the module request cost next. A separate instrumented
replay (`emission.md`) isolates C costs on one edit per project.

| Edit | Body hits | Generation ms | Signatures ms | Validation ms | Decompression ms | Runtime selection ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Formatter options | 420/422 | 57.09 | 11.22 | 4.91 | 9.88 | 0.49 |
| Build tool messages | 233/235 | 26.65 | 6.63 | 3.25 | 1.48 | 0.78 |
| KV store | 175/177 | 19.32 | 4.40 | 2.05 | 0.00 | 0.59 |

Inspect repeated signature decisions across all three projects first.
Test the plain-text budget separately on the formatter, where 253 hits
needed decompression. Keep the memory ceiling and compare every C output
against fresh emission after edits and undo. Per-fragment clocks add
overhead. Verify any 10% emission gain with repeated matched timings
outside this replay.

### Callback checks and edit latency after #528

[Run 53015031092](https://github.com/CristianNichifor/crank-lang/actions/runs/53015031092)
compared `b7efc9f21138` with `d4702324be07` on Python 3.14.0. All four
isolated arms passed the 240-request correctness schedule. On the sustained
Xeon 6975P-C runner, checking through hosted C took 150.8 ms at the median
for KV store edits and reversals (148.2–157.8 ms). All 18 met 200 ms, but
only 7 met 150 ms. Peak retained Python allocations after an edit or undo
were 18.50 MB, within 20 MB. The module worker's 97.4 MiB peak RSS measures
the whole process separately. Instruction counters were unavailable.

The six-round controls measured the following candidate wall times.
Paired changes combine edits and undos. The final column shows the
range across six additional rounds comparing the candidate with itself.

| Control runner | Edit median ms | Undo median ms | ≤200 ms | Paired change | Same revision |
| --- | ---: | ---: | ---: | ---: | ---: |
| EPYC 9V74 | 155.60 | 154.97 | 36/36 | −0.09% | −7.63% to +2.41% |
| Neoverse-V3 | 118.76 | 117.14 | 36/36 | −1.02% | −0.42% to +2.31% |

On a separate EPYC 9V74 runner the two paired rounds missed 200 ms on
both revisions. Candidate medians were 203.89 and 200.85 ms against
200.32 and 203.50 ms for the base. The ARM64 change warrants a repeat
because the paired rounds ranged from −2.52% to +0.79%. Neither a
consistent latency gain nor the 1% cold overhead limit is established.

The Xeon paired body replay recorded ten operations in each cell below
for imported `core:sort_by` callbacks. Times are CPU ms per group of ten.

| Revision | Change | Snapshot | Clone | Instantiate | Generated checks |
| --- | --- | ---: | ---: | ---: | ---: |
| Base | Edit | 1.796 | 2.059 | 0.468 | 7.657 |
| Base | Undo | 1.799 | 2.050 | 0.459 | 7.649 |
| Candidate | Edit | 1.577 | 1.846 | 0.484 | 7.486 |
| Candidate | Undo | 1.608 | 1.793 | 0.443 | 7.383 |

Both revisions reused all ten body walks in each direction and still
checked each callback. Cloning and instantiation can occur inside those
checks. Adding the columns would double count work. This single replay
cannot isolate the effect of cloning on request latency.

Profile the generated `quick_sort` check first (2.975 ms on edit and
2.969 ms on undo). Separate repeated lookup work from the capture and
ownership checks that must stay fresh. In the separate phase replay,
checking cost 42.645 ms and other module request work 18.962 ms on edit.
Break down that remaining module work before expanding the instance
cache. Verify fresh IR and C parity and repeat unprofiled paired timings
on both architectures.

### Linkage work on private edits

A kept C request compares the ordered list of each function's call sites
with the last successful emission. This includes duplicate calls. Equal
lists let the emitter reuse both immutable adjacency maps and any computed
mutual recursion set. Signature decisions still use the current types,
parameters, body sizes and loop facts. An edge change rebuilds the index.
The per-store budget for the extra index storage is 256 KiB. A graph
that exceeds the budget is used only during the request.

The [emitter checks](../../tests/test_module_c.py) change a return value
inside a recursive pair while forbidding index construction. They then
remove an edge and undo the change, comparing every C bundle with fresh
emission. Another test sets the budget to zero. The [unit ordering
checks](../../tests/test_native_unit_dependencies.py) compare the C
assembly with the original newline and declaration order rules.

Use the hosted private-edit workflow's `emission.md` table **Native unit
assembly** to read the graph reuse flag and the three subtotals inside
Other generation. Compare the signatures column separately, since it
includes the first call graph query when the emitter needs it there.
Use the paired KV controls for elapsed time, the sustained replay for
retained allocations and [linked saves](../reports/build-watch.md) for
the cost of invoking the external linker. The latter also covers the
ordinary quoted Clang trace parser. Mixed or escaped arguments still use
the full parser. Graph reuse alone does not establish a latency gain.

### Hosted #559 replay and the cost of packed C bodies

The [#559 replay](https://github.com/CristianNichifor/crank-lang/actions/runs/53151766224)
compared `31213cfe00f3` with `9b0baa07b402` on Python 3.14.0. All 240
requests per isolated arm passed the correctness and coverage checks.
Module worker peak RSS was 97.2 MiB. On the sustained x64 host all 18 KV
store edits and reversals through hosted C took 138.6–149.0 ms (median
142.0 ms). Peak retained KV allocations were 18.95 MB against the 20 MB
limit. Instruction counters were unavailable.

| Control host | Edit median ms | Undo median ms | ≤200 ms | Paired store change | Same-revision range |
| --- | ---: | ---: | ---: | ---: | ---: |
| x64 | 148.26 | 147.90 | 36/36 | −3.30% | −0.78% to +11.25% |
| ARM64 | 176.83 | 173.52 | 36/36 | −3.37% | −1.49% to +1.75% |

The six paired rounds spanned −4.83% to −1.45% on x64 and −4.58% to
+2.25% on ARM64. Both cold overhead checks remain unresolved after
allowing for same-revision variation. A separate two-round x64 job
measured store medians of 201.00 and 201.06 ms, so the 200 ms target
still depends on the runner.

The separate instrumented replay recorded these edit times in milliseconds.
Generation includes the columns to its right except the final hit count.
Setup runs before generation. Native units measures C assembly before Clang.

| Edit | Body hits | Setup | Generation | Signatures | Validation | Inflate | Native units | Packed hits |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| KV store | 178/180 | 12.650 | 17.730 | 3.719 | 1.880 | 0.000 | 1.383 | 0 |
| Formatter options | 423/425 | 7.223 | 52.819 | 10.214 | 4.559 | 9.895 | 5.643 | 259 |
| Build tool messages | 236/238 | 7.370 | 25.380 | 6.051 | 3.112 | 1.462 | 2.390 | 69 |

The linkage graph was reused for every KV and build tool edit and undo.
Neither formatter request reported reuse. Inflating cached bodies took 9.926 ms
on formatter undo as well. KV has no such cost in this replay.

The next trial keeps the 1 MiB per-store plain text allowance. On first
reuse beyond it, the emitter tries Python 3.14's optional standard library
Zstandard codec with frame checksums and falls back to zlib when unavailable.
Only the process-local cache changes. The [edit and undo tests](../../tests/test_module_c.py)
compare the C bundles against fresh emission. In the next `emission.md`,
compare Zstd hits with compressed hits and use packed hit bytes to track
compressed input volume. Check elapsed time in matched runs without the
fragment clocks and recheck retained memory. #559 predates this trial.

### Hosted #562 replay and sparse call graphs

The [#562 replay](https://github.com/CristianNichifor/crank-lang/actions/runs/53158584922)
compared `e25aa14e6e81` with `3c54367244ae` on Python 3.14.0. All 240
requests per isolated arm passed correctness and coverage checks. The
module worker peaked at 97.9 MiB RSS. On the sustained x64 host all 18 KV
store edits and reversals through hosted C finished within 150 ms
(median 138.0 ms, range 136.8–144.9). Peak retained Python allocations
were 18.93 MB against the 20 MB ceiling. Instruction counts were unavailable.

| Control host | Edit median ms | Undo median ms | ≤200 ms | Paired store change | Cold rounds ≤1% overhead | Cold sensitivity range |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| x64 | 152.16 | 150.29 | 36/36 | +0.56% | 5/6 | −4.12% to +3.35% |
| ARM64 | 114.50 | 113.82 | 36/36 | −2.31% | 6/6 | −6.32% to +1.53% |

Both paired store medians fall within same-revision variation. The cold
sensitivity ranges include same-revision noise and leave the 1% limit
unresolved on both hosts. A separate two-round x64 job measured candidate
store medians of 144.66 and 138.08 ms. The x64 control still missed the
tighter 150 ms median goal in both directions.

The instrumented replay recorded identical compressed hit counts and
input volumes on edit and undo. Every compressed hit used Zstandard.

| Request | Packed hits | Packed bytes | Inflate edit / undo ms | Generation edit / undo ms |
| --- | ---: | ---: | ---: | ---: |
| KV store | 0 | 0 | 0 / 0 | 17.035 / 17.010 |
| Formatter options | 259 | 505,562 | 5.985 / 5.954 | 48.824 / 48.787 |
| Build tool messages | 69 | 86,118 | 1.030 / 1.025 | 23.639 / 23.803 |

Formatter edit decompression fell from 9.895 ms in #559 to 5.985 ms.
These separate runs cannot isolate the codec's effect. On KV the paired
store edit spent 41.916 ms checking, 19.395 ms in other module request
work, 17.957 ms generating C and 13.296 ms setting up the emitter.

Neither formatter request reported graph reuse in #559 or #562. Those
runs cannot distinguish a graph above budget from changed sites or an
unused graph. The next trial keeps up to four distinct neighbors per
node in a tuple and larger sets in a frozen hash table. The original
ordered call sites still determine reuse, including duplicates. The
[graph checks](../../tests/test_module_c.py) compare both directions with
a fresh index and cover repeated sites, dense hubs, cycles and a zero
budget. In the next `emission.md`, check **Budget bytes** against 256 KiB
and **Over budget** for graphs discarded on publication. Zero bytes with
no overflow means the emitter never requested the index. Compare signature
time and retained memory before attributing a speedup to graph reuse.

### Hosted #565 replay and module request costs

The [#565 replay](https://github.com/CristianNichifor/crank-lang/actions/runs/53165887096)
compared `c7638d653747` with `0d7bd82880f2` on Python 3.14.0. All 240
requests per isolated arm passed correctness and coverage checks. The module
worker peaked at 97.3 MiB RSS. On the sustained x64 host, KV store edits
and reversals through hosted C took a median 147.9 ms (145.1–155.9).
All 18 met 200 ms and 13 met 150 ms. Retained Python allocations peaked at
18.89 MB against the 20 MB ceiling. Instruction counts were unavailable.

| Control host | Edit median ms | Undo median ms | ≤200 ms | Paired store change | Cold rounds ≤1% overhead | Cold sensitivity range |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| x64 | 206.04 | 205.36 | 0/36 | −0.02% | 6/6 | −3.53% to +3.71% |
| ARM64 | 181.05 | 178.54 | 36/36 | −0.96% | 5/6 | −5.99% to +3.34% |

The base also missed all 36 requests on the x64 control. Both paired
store changes fell within same-revision variation. A separate two-round
x64 job measured candidate store medians of 163.68 and 158.24 ms. Keep
the cross-host 200 ms target and the 1% cold overhead limit open.

Every instrumented edit and undo reused the call graph. All ten fit the
256 KiB budget. Formatter reuse improved from zero of two in #562 to
two of two here. The earlier run did not record the reason for the misses.

| Request | Graph bytes | Packed hits | Inflate edit / undo ms | Generation edit / undo ms |
| --- | ---: | ---: | ---: | ---: |
| KV store | 54,584 | 0 | 0 / 0 | 18.828 / 18.989 |
| Formatter options | 212,704 | 259 | 6.145 / 6.128 | 52.904 / 54.309 |
| Build tool messages | 64,696 | 69 | 1.060 / 1.073 | 25.897 / 26.038 |

The paired KV store replay spent 43.195 / 44.169 ms checking on edit /
undo, with 21.195 / 21.729 ms still charged to the outer module request.
That remainder exceeded C generation (18.930 / 18.561 ms) in both cases.
These measurements do not identify a safe additional cache.

The next hosted replay splits this remainder in both compiler trees.
Read `paired-phases.md` for module setup, source and import resolution,
dependency validation, rechecking, unit discovery and preparation,
interface declaration, inference and retention, and final program rules
and warnings. Times are exclusive. A dependency recheck is charged to
its own scopes even when reached while validating an importer. The
[module profile test](../../tests/test_module_c.py) reconciles the totals
and compares edit and undo with fresh C. These scopes run only during
the instrumented pass. Use the separate timing controls for elapsed costs.

### Hosted #567 replay and changed-source work

The [#567 replay](https://github.com/CristianNichifor/crank-lang/actions/runs/53174633347)
compared `1b7353413aac` with `4ae907f0b79f` on Python 3.14.0. All 240
requests per isolated arm passed correctness and coverage checks. The module
worker peaked at 97.4 MiB RSS. KV retained 18.89 MB at peak. All 18
sustained x64 store edits and undos missed 200 ms (median 226.0 ms,
217.2–240.5). Instruction counts were unavailable.

| Control host | Edit median ms | Undo median ms | ≤200 ms | Paired store change | Cold rounds ≤1% overhead | Cold sensitivity range |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| x64 | 195.90 | 194.31 | 29/36 | −0.16% | 5/6 | −3.43% to +2.93% |
| ARM64 | 181.17 | 178.56 | 36/36 | −1.51% | 3/6 | −6.27% to +7.91% |

Both bases met the same number of requests as their candidates. Paired
store changes fell within same-revision variation. Cold overhead remains
unresolved. The separate matched x64 job measured candidate store medians
of 217.90 and 216.06 ms against 216.58 and 214.12 ms on its base. The
difference from #565's sustained median alone cannot establish a regression.

The new exclusive clocks in `paired-phases.md` split the module request
on the instrumented x64 worker. Each cell gives candidate edit / undo ms.

| File | Source and imports | Unit discovery | Dependency validation | Outer remainder |
| --- | ---: | ---: | ---: | ---: |
| main.crk | 11.883 / 10.801 | 7.400 / 6.623 | 0.260 / 0.271 | 0.665 / 0.627 |
| store.crk | 11.882 / 12.337 | 8.205 / 8.523 | 3.098 / 3.011 | 0.120 / 0.115 |
| commands.crk | 4.955 / 4.955 | 2.156 / 2.169 | 1.032 / 1.047 | 0.097 / 0.098 |

The source and imports phase includes parsing changed files. Checking
remained the largest separate cost on store edits (64.595 ms).

The next change reuses identifier and operator classifications across
4,096-character lexer stretches in the same parser invocation. At a
stretch boundary it drops the table if more than 256 spellings accumulated.
Each occurrence keeps its own location. No symbol ID crosses a parse.
The [store source test](../../tests/test_lexer_stretches.py) reduces symbol
lookups from 544 to 222 against clearing the table at every boundary
and compares tokens, symbols and diagnostics to the reference lexer.
A separate literal check skips the whole-program closure regex only when
neither required spelling occurs. Files and import targets are still
read and resolved on every request.

The next hosted profile separates **source bytes and digest**, **module
syntax** and **import targets** from the remaining source and import
resolution time. Add the four rows when comparing against #567. Use
paired elapsed times to assess speed and cold overhead. Lookup counts
alone cannot predict either.

### Hosted #568 replay and repeated names

The [#568 sustained x64 replay](https://github.com/CristianNichifor/crank-lang/actions/runs/53178067221)
passed correctness and coverage checks on 240 requests per isolated arm.
KV store edits and reversals through hosted C took a median 145.3 ms
(139.1–157.1). All 18 met 200 ms and 17 met 150 ms. Retained Python
allocations peaked at 18.89 MB. Module worker peak RSS was 98.9 MiB.
This sustained job alone cannot establish the 1% cold overhead limit
or attribute a speedup to the lexer change.

The separate Python 3.14 profile compared `56ef87c2fc34` with
`0c312bc8828d`. Exclusive times for the KV store request are in ms.

| Phase | Base edit | Candidate edit | Base undo | Candidate undo |
| --- | ---: | ---: | ---: | ---: |
| Module syntax | 5.563 | 5.466 | 5.525 | 5.439 |
| Source bytes and digest | 0.530 | 0.517 | 0.521 | 0.543 |
| Import targets | 0.991 | 1.045 | 1.009 | 0.990 |
| Remaining source and import resolution | 0.660 | 0.378 | 0.646 | 0.393 |
| Unit discovery | 5.278 | 5.293 | 5.273 | 5.396 |
| Dependency validation | 2.093 | 2.079 | 2.171 | 2.171 |
| Checking | 42.669 | 42.212 | 43.261 | 42.334 |

The next change targets repeated name scans during discovery and
interface comparison. Plain local spellings cannot name imported
declarations. The discovery walk skips queueing them and still follows
nested values, type arguments and generated names. Interface text without
numbered markers can pass through unchanged when there is no generated
name mapping. A complete word already translated inside a signature can
use the same module's cached answer. Composite text still resolves word
by word. [Differential checks](../../tests/test_module_discovery_mentions.py)
cover renumbering, generated locals, nested spellings and Unicode.

In the next paired profile, add **local declaration mentions** and
**imported declaration copies** to the remaining **unit discovery**
time, and **interface comparison** to **dependency validation**, for
comparisons with #568. These scopes run only during the pass replay.
Check the elapsed controls separately before claiming a latency gain.

### Repeated declarations after #571

Both sustained x64 runs passed the 240-request correctness schedule in
each arm and peaked at 18.89 MB of retained Python allocations, within
20 MB. The table counts 18 KV store edits and reversals through hosted C
on each machine. Neither run establishes the 1% cold overhead limit.

| Run | Host | Median ms | Range ms | ≤150 ms | ≤200 ms |
| --- | --- | ---: | ---: | ---: | ---: |
| [#568](https://github.com/CristianNichifor/crank-lang/actions/runs/53178067221) | Xeon 6975P-C | 145.3 | 139.1–157.1 | 17 | 18 |
| [#571](https://github.com/CristianNichifor/crank-lang/actions/runs/53188982977) | EPYC 7763 | 222.6 | 211.8–240.5 | 0 | 0 |

Compare changes on the same host. The separate instrumented replay spent
3.81 and 6.00 ms respectively forming KV store signatures on edit, despite
178 of 180 body hits on #571. Formatter signatures cost 10.15 and 15.47 ms.
Checking remained the largest KV store phase at 42.21 and 65.53 ms.

The incremental emitter now records the types requested by signatures.
If their order, record definitions and name mappings agree, the next
request can reuse declarations before emitting bodies. A changed or
shortened sequence rebuilds the prefix. Every request still chooses the
current linkage, calling conventions and symbols. Only a successful
publication can replace the snapshot. Its 128 KiB accounting budget per
store sums Python object sizes once per identity, including type instance
dictionaries, nested arguments, names and declarations. Unrecognized or
oversized graphs skip retention. Measure whole-session retained memory
separately because objects can be shared and allocator overhead varies.
[Replay tests](../../tests/test_module_signature_types.py) cover nested
changes, descriptor passing, shorter sequences and unpublished requests.

Older profiles without the counter display **n/a**. A recorded count
must be a nonnegative integer. Check **Reused declarations** in the next hosted `emission.md` report.
The records and names check moves from body work into signatures, so
compare total generation time and uninstrumented latency as well.

### KV edit latency after #583

[Run 53226565231](https://github.com/CristianNichifor/crank-lang/actions/runs/53226565231)
compared `144607043e8e` with `bbe635ed8b4c` on Python 3.14. Counts include
both store edits and reversals through hosted C. Control jobs also
ran six alternating rounds of the candidate against itself.

| Job and CPU | Candidate ≤150 ms | ≤200 ms | Paired store change | Same-revision store range | Paired cold change |
| --- | ---: | ---: | ---: | ---: | ---: |
| Two paired rounds, EPYC 9V45 | 12/12 | 12/12 | −1.2% | — | +1.20% |
| Six control rounds, EPYC 9V45 | 34/36 | 36/36 | −3.29% | −9.62% to +19.36% | −3.76% |
| Six control rounds, Neoverse N2 | 0/36 | 36/36 | −0.54% | −5.66% to +0.18% | +1.10% |
| Sustained, EPYC 7763 | 0/18 | 0/18 | — | — | — |

The two paired store medians were 121.06 → 121.20 and 123.06 → 119.90 ms.
Both control changes fell within same-revision variation. Cold overhead
remains unresolved against 1%. Five of six x64 and two of six ARM64 rounds
met that limit. The sustained job took 208.1 ms at the median
(203.8–219.6). All isolated arms passed the 240-request correctness
schedule. Peak retained Python allocations stayed below 20 MB at 18.91 MB.
Module worker peak RSS was 97.1 MiB.

In the separate paired phase replay, C generation took 23.98 → 21.74 ms
on edit and 24.22 → 21.61 ms on undo. The candidate emission trace reused 76
signature declarations and 178 of 180 bodies each time. Checking remained
the largest phase at 61.66 and 63.57 ms. The generated `quick_sort`
body accounted for 4.80 and 5.18 ms of 11.39 and 12.89 ms spent checking
generated `sort_by` callbacks in the separate body replay.

The next trial reduces repeated work in calls where several reads follow
the last mutable argument. Once all writers are known, a read that mentions
none of the lent roots needs no second storage walk. Reads between writers
still participate in later conflicts. [Call tests](../../tests/test_call_accesses.py)
cover those conflicts, index operands, nested writes and reference arguments.
The body replay now counts shared-root, mentioned-root and diagnostic-order
requests per generated function. On the [small sort fixture](../../tests/test_sort_by_trace.py),
edit and undo each went from 111 to 44 shared-root requests and 111 to
zero diagnostic-order requests. Both versions made 67 mentioned-root
requests. Compare KV counts in `sort_by_trace` and
uninstrumented edit, undo and cold times separately.

### KV timing and first edits after #588

[Run 53238889892](https://github.com/CristianNichifor/crank-lang/actions/runs/53238889892)
compared `5965c4b3393d` with `7f3962130959` on Python 3.14. The times below
are uninstrumented candidate medians in milliseconds. Each round measures
three store edits alternating with three undos. The first edit follows
earlier requests in the same process. Counts cover all six requests.

| Job and CPU | First edit | Later edits | Undo | ≤150 ms | ≤200 ms | Paired store change | Paired cold change |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Two paired rounds, EPYC 7763 | 231.2 | 213.6 | 207.2 | 0/12 | 0/12 | −4.66% | −0.88% |
| Six control rounds, Xeon 6975P-C | 138.5 | 133.1 | 132.2 | 36/36 | 36/36 | −2.04% | −0.15% |
| Six control rounds, Neoverse N2 | 172.7 | 163.1 | 163.9 | 0/36 | 36/36 | −1.09% | −0.82% |
| Three sustained rounds, Xeon 6975P-C | 144.6 | 136.9 | 135.9 | 17/18 | 18/18 | — | — |

The sustained median was 136.9 ms (133.3–150.5). The first store edit
was slowest in 16 of 17 candidate rounds, including the sole sustained
miss at 150 ms. On EPYC both trees missed 200 ms throughout. Even later
edits need work there. Round medians moved from 229.5 to 214.2 and
215.4 to 209.7 ms. Candidate wall time exceeded process CPU time by at
most 0.04 ms per store request. The EPYC job lacked a phase breakdown
and a same-revision control.

On Xeon, store change fell inside same-revision variation (−5.42% to
+6.78%). On ARM64 the paired range (−3.98% to +1.14%) overlapped
zero and the same-revision range (−0.25% to +2.09%). Both control jobs
met the 1% cold limit in all six paired rounds, with control variation
still too wide to resolve that budget. Every isolated arm passed the
240-request schedule. Peak retained Python allocations stayed below
19 MB and module worker peak RSS was 95.5 MiB. Instruction counts
were unavailable.

The separate Xeon phase replay measured 41.11 and 41.37 ms checking
on edit and undo, then 17.04 and 16.69 ms generating C. Both generated
`sort_by` traces recorded 44 shared-root, 67 mentioned-root and zero
diagnostic-order requests. The phase replay measured repeat edits.
The next replay starts verification on a fresh module store and records
the first store edit alongside the existing repeat profile in
`paired-phases.md`. Both paths check the same outputs against fresh
compilation. Compare them within each tree before attributing the
difference to a compiler pass.

### First store edit after #590

[Run 53243729011](https://github.com/CristianNichifor/crank-lang/actions/runs/53243729011)
compared `6d3ef4c2bd70` with `1ec8e9657dc8`. The first store edit was
slowest in 15 of 17 candidate rounds. Candidate requests within 200 ms
numbered 11/12 in the two paired rounds, 35/36 on the x64 control runner,
36/36 on ARM64 and 18/18 sustained. None met 150 ms. The two paired
store medians rose 2.7% overall. The x64 and ARM64 control jobs recorded
−0.61% and −1.14% within same-revision variation. Sustained latency was
183.6 ms at the median (169.0–194.5). All 240 requests per isolated arm
passed and peak retained Python allocations reached 18.91 MB.

In the separate EPYC 9V74 replay, emitter setup took 23.26 ms on the
first candidate edit and 16.88 ms on repeat. The base showed the same
pattern (24.57 and 16.71 ms), as did the independent candidate profile
(27.90 and 17.29 ms). Interface comparison added 0.91 ms on the first
candidate edit. Checking took 43.64 and 43.80 ms.

A replaced function may need two declaration walks on first edit.
The next trial folds each same-file token into its node during these
walks. The declaration token carries the file, and the node retains the
token kind and text. Other files and loose tokens keep their own
encoding. Cold requests still leave content unknown. The
[round-trip tests](../../tests/test_fragment_digests.py) recover the
lowered declaration with positions removed. `paired-phases.md` separates
prior and current walk counts and times inside emitter setup. Compare
them with the uninstrumented latencies before claiming a speedup.

### Declaration walks after #595

[Run 53258810233](https://github.com/CristianNichifor/crank-lang/actions/runs/53258810233)
compared `3fbc99d30fde` with `284129a25d75` on Python 3.14. Counts
include store edits and undos through hosted C. Changes are medians
of paired round ratios. Each control job also ran six rounds of the
candidate against itself.

| Job and CPU | Candidate ≤150 ms | ≤200 ms | Paired store change | Same-revision store range | Paired cold change |
| --- | ---: | ---: | ---: | ---: | ---: |
| Two paired rounds, EPYC 7763 | 0/12 | 1/12 | −0.99% | — | +0.01% |
| Six control rounds, EPYC 9V45 | 36/36 | 36/36 | −5.31% | −1.42% to +9.58% | −1.94% |
| Six control rounds, Neoverse N2 | 0/36 | 36/36 | +0.00% | −0.93% to +3.00% | +0.02% |
| Three sustained rounds, Xeon 6973P-C | 18/18 | 18/18 | — | — | — |

On EPYC 7763 both trees missed 200 ms on 11 of 12 requests. On EPYC
9V45 the paired changes spanned −20.02% to +0.45%. The cold overhead
limit of 1% remains unresolved on both control runners. The sustained
median was 134.5 ms (130.8–140.1). All isolated arms passed the
240-request schedule and peak retained Python allocations stayed below
19 MB. The different CPUs preclude a direct sustained comparison to #590.

The separate Xeon candidate replay measured these declaration walks
within emitter setup. Times are milliseconds. The base lacked walk
counters.

| Store request | Prior count / ms | Current count / ms | Emitter setup ms |
| --- | ---: | ---: | ---: |
| First edit | 60 / 6.442 | 60 / 5.068 | 19.564 |
| Repeat edit | 0 / 0.000 | 60 / 5.647 | 14.095 |
| Undo after repeat | 0 / 0.000 | 60 / 5.536 | 13.773 |

An independent candidate replay also walked 60 prior declarations on
first edit (6.139 ms) and zero on repeat. These measurements locate
the extra work. They do not establish an end-to-end speedup from the
compact encoding. The paired candidate's total instrumented first edit
was 1.62 ms faster than repeat despite 5.47 ms more setup. Keep cold
requests lazy and evaluate further reductions in current declaration
work across both edit and undo.

### Original estimate

Estimates for the kv `store.crk` edit, the most expensive one measured. Only the first two rows are measured.

| Step | Now in the store | Layer 1 |
| --- | ---: | ---: |
| Import graph, reading and hashing sources | 12 | 12 |
| Parse, check, lower and analyse one module | 220-250 | 220-250 |
| Compiler identity check | - | 15 |
| C of one module | - | 15-30 |
| Program step | - | 20-40 |
| **Total, ms** | **231-262** | **280-350** |

An earlier version gave 140-190 ms with layer 2. The prototype does not support that, so the 200 ms goal is at
risk for this edit. What a lower fixed cost per edit brings is not measured yet.

Layer 1 alone should bring `main.crk` to about 210-270 ms, and the other projects under 200 ms. The program step is the least certain row: it must
not walk function bodies, or it becomes today's session again.

## 6. What stays slow

| Case | Behaviour |
| --- | --- |
| An edit with an error | a session (`--watch`, the language server) answers for one faulty module from its store (`module_faults.py`); elsewhere the store only answers "no fault", and the ordinary check writes the message |
| `own fn`, `closure_in`, C declarations, files per target, an arena held by a task | the whole program is compiled, as with `--cache on` |
| An edit of an exported signature or generic body | the module and every module that used it |
| The first request | about today's cold cost, plus keeping the records |

The 200 ms goal is for private edits without an error. `tests/test_module_faults.py` compares the
store's own diagnostics with the ordinary ones over random edits.

## 7. Correctness

**Rule.** Every answer equals a clean build: same C bytes, manifest and warnings, same IR after renaming,
and the ordinary diagnostics for any fault.

| Guard | What it catches |
| --- | --- |
| A verify mode recompiles every kept part and compares; a difference is a compiler error naming the module and part | a key that misses something |
| Random edit sequences on kv, edit-reuse and generated projects: bodies, signatures, generics, imports, traits, errors and reverts | wrong reuse over several steps |
| One edit for each kind of fact | an importer that is not rechecked |
| Remove one part of each key: the random test must fail | a test that cannot find the fault |
| All of `tests/pass` and `tests/reject`, with up to six edits each, against a clean build | rare language features |
| A failed request publishes nothing | an error hidden by an older success |

## 8. Slices

| # | Slice | Accept when | Stop when |
| --- | --- | --- | --- |
| 1 | A resident store as a measured benchmark: private edits on the three projects, instructions and ms | the table of section 1 is reproduced by a checked-in tool | - |
| 1b | Reduce the fixed cost per edit | the kv `store.crk` recheck falls, measured with slice 1; every answer stays equal | - |
| 3 | Keep lowered modules and join them (slice F) | IR equals a clean build on the corpus; a body edit lowers one module; the program step takes at most 40 ms on kv | the step must walk bodies |
| 4 | C per module (slice G) | C bytes equal a clean build; a body edit emits one module; the 200 ms goal is met on the three projects | - |
| 5 | Remove `SemanticSession`, `FunctionReuseSession` and `CEmissionSession` | benchmarks and tests use the new session; no edit is slower than before | - |
| 2 | Only if an edit still misses 200 ms after slice 4: keep instances inside a module (layer 2), closure copies included | the kv `store.crk` recheck falls by 40% or more; verify mode and random edits pass | an instance reads something outside `take`, or the gain is under 20% |

The table gives the order. Slice 2 was second until its prototype gave 21.8% where 40% was asked (section 4).

Slices 1, 1b, 3 and 4 are built (#315, #316, #322 and `crank_lang/incremental/module_c.py`). They are off by
default. [`crank build --watch --watch-compiler incremental`](../guides/compiler-guide.md#build-on-every-save)
opts into the module store. From the edit to the C text, with garbage collection after the answer:

| Edit | Before slice 4, ms | With slice 4, ms |
| --- | ---: | ---: |
| kv, `store.crk` | 685 | 295 |
| kv, `main.crk` | 637 | 212 |
| kv, `commands.crk` | 454 | 109 |
| edit-reuse, three edits | 352-399 | 90-164 |
| generated project | 384 | 136 |

The right column was measured before the kept texts were compressed, which adds 20 to 56 M instructions to an
edit. The goal is met on edit-reuse and the generated project and missed on two edits of kv, where the
check of the edited module alone takes 127 and 206 ms. That check is the next thing to reduce.
Each slice is one pull request that can be reverted alone.

Limits for every slice: no instruction count of a compiled program rises, a cold build costs at most 1% more,
and memory held after an edit on kv stays under 20 MB (today the session holds 10.3 MB and the store 4.3 MB).

## 9. Decisions

Agreed by the owner on 2026-12-24.

| # | Question | Decision |
| --- | --- | --- |
| Q1 | Is the goal 200 ms to the C text, or to a finished binary? | To the C text. Clang's time for the edited unit comes on top and has not been measured here |
| Q2 | May an edit with an error stay slower at first? | Yes; it needs its own design |
| Q3 | Remove the old sessions in slice 5? | Yes, once the new session replaces them. Two reuse systems double the risk (module interfaces, Q4) |
