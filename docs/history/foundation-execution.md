# Foundational implementation programme

Baseline: `2f9662b`, finite nested owning storage. The user authorized all seven
phases below. A phase is complete only after implementation, independent review,
appropriate differential/sanitizer checks and integration. Design proposals are
not completed features. Benchmark archives remain historical evidence.

| Phase | Deliverable | Current state / dependency |
| --- | --- | --- |
| 1. Transfer and extraction | Total consuming record destructuring; replacement returning the previous value; indexed extraction without holes | Atomic record destructuring implemented and gated (14545bd). Indexed replacement/removal and non-unwinding interpreter trap parity are implemented; their integration gate passed (1,067/1,067 checks). |
| 2. Scoped mutable access | Scoped element aliases, field reborrowing and mutable iteration with parent relocation excluded | Implemented and gated (feebf51): lexical mutable aliases, transitive reborrow suspension and mutable owning-element iteration. Whole-root exclusion remains conservative. |
| 3. Library invariants | Private fields, controlled construction, lexical module isolation | Implemented and independently verified: private fields, controlled construction and both directions of module-name isolation. Gate: 935/935 conformance, 329 units, 89 sanitizer cases, 502 Wasm entry comparisons. |
| 4. Foundational libraries | Owned validated Text and Map/Set with failure-safe growth and removal | Text implemented and gated (8ea9fa2). UTF-8-keyed Map construction, lookup, add, copyable set and rehash implemented and gated (1a7dcd4). Insert-only UTF-8 Set implemented and gated (3dc3062). Owning update/removal and Set removal are implemented and gated (1,067/1,067 checks). Explicit nominal copyable-key policies and core.key_map/core.key_set passed the combined 1,129/1,129 integration gate. Owning-key readonly borrowing is implemented and passed the 1,136/1,136 integration gate described below. |
| 5. Reference application | Hashed config duplicate detection and equivalent cross-language benchmarks | Hashed parser and equivalent ports implemented and gated. Five-round measurements at d2ef56e passed 1,585 preflight comparisons and independent audit; archived in benchmarks/config-hashed/results/d2ef56e. Linear sources and archives remain unchanged. Comparisons include library and allocation differences, not compiler effects alone. |
| 6. Allocation domains | Allocator capabilities, originating deallocator, domain lifetime and reset checks | Hosted flat arenas implemented and gated (1,084/1,084 checks): provenance, actual-cleanup reset checks, original-domain growth, zero-capacity identity and live-block routing. See [the API](../reference/arenas.md). Nested ownership/provenance, explicit arena-backed List/Text/Map/Set/ByteBuf and the arena config parser are implemented. Their combined gate passed 1,108/1,108 checks with 112 sanitizer fixtures and 580 differential entry comparisons. The audited five-round hosted arena benchmark at 5fc5e15 includes mandatory peak RSS for all seven variants (archive commit ec7efb6). Fixed-region arenas and closed borrowed allocator authority passed the combined 1,129/1,129 gate: 115 sanitizer fixtures, 598 differential entries across 150 supported fixtures, zero unsupported. Targeted Wasmtime checks passed 48 calls across eight modules. See docs/reference/fixed-regions.md and docs/reference/allocator-authority.md. |
| 7. Portability | Repeatable ARM64 and standalone Wasm validation | ARM64 emulation smoke passed. Wasmtime 51.0.0 passed 114 calls across 22 Direct/Clang modules at clean commit e8f1510, independently audited. Real ARM64 hardware and ARM sanitizer validation are deferred to GitHub Actions after repository publication, as requested. |

Implementation workers and an independent reviewer share a working tree with
the coordinator. Changes are divided by owned files. One full
gate runs after each coherent slice freezes; a bug fix requires a new freeze and
the checks justified by that change. Timed benchmarks run only after correctness
preflight and a coordinated quiet window.

## Standalone Wasm checks

The runner uses Wasmtime's native engine through its Python embedding API; it
does not use Node/V8 or claim WASI/component-model coverage. It explicitly
supports the integer and byte imports used by its corpus, rejecting unknown
imports rather than silently stubbing them. Host callbacks are synchronous and
validate memory ranges. Float-formatting parity is outside this corpus.

From the repository root:

```sh
python3 -m venv outputs/portability-tools
outputs/portability-tools/bin/python -m pip install -r scripts/requirements-portability.txt
outputs/portability-tools/bin/python scripts/check_wasmtime.py
```

An immutable extracted compiler can be selected with `--compiler-root PATH`;
`--output-dir PATH` selects artifact/report storage. The runner records source
and module hashes, commands, runtime version and checked call counts. It verifies
source hashes again after the run. There are no timings.

Initial validation used archived `2f9662b` with Wasmtime 51.0.0: 42 calls across
eight Direct/Clang modules. Each instance was reused for three rounds. The corpus
covers scalar collections, nested owning rows, config success/duplicate errors,
and two-page allocation failure followed by recovery and zero-live checks.

Wasmtime API reference: <https://bytecodealliance.github.io/wasmtime-py/>.
ARM64 emulation commands and limitations are in
[the operational contract](../reference/operational-contract.md#storage-specific-arm64-smoke).

## Latest integration checkpoint

The insert-only Set gate passed 1,029 conformance cases, 102 native sanitizer
fixtures and 528 Direct/Clang entry comparisons over 134 supported fixtures.
Compiler unit tests passed (expected discovery count 388; the gate does not print
that count). Set is integrated at `3dc3062`.

The standalone Wasmtime v3 runner is integrated at `e8f1510`. Its clean-commit
report is `outputs/wasmtime-check-v3/report.json`, SHA-256
`3ac6eb11048daa89878585d56387dbb39268c687ba6782330c49595b3f249444`.
Independent review checked all 68 source pins, 22 module hashes, decoded memory
limits and 114 call records. Non-OOM calls consumed their entire inputs. The
six-page OOM input was 560,000 bytes; Direct consumed 131,072 bytes per call and
Clang consumed 65,536, so these failures occurred before input reading finished.
Both guests then handled ordinary calls successfully on the same instance.
Trap checks used fresh instances and establish no post-trap recovery guarantee.
Earlier reports remain unchanged. See [Portability evidence](../guides/portability.md)
for the corpus, reproduction command and exclusions.

Current integration: indexed replacement/removal, owning Map update/removal and
Set removal are implemented and gated: 1,067/1,067 conformance checks,
106 native sanitizer fixtures and 554 Direct/Clang entry comparisons across
141 supported fixtures, with none unsupported. Nested ownership/domain effects, arena-backed collections, and the arena parser/reference ports now exist in the working tree. Their combined integration gate passed 1,108/1,108 checks; the new benchmark remains pending. Real ARM64 hardware validation remains deferred until publication. Hosted flat arenas now pass a separate full
gate of 1,084 checks. No new timing run was part of this checkpoint.


## Active integration and subsequent foundations

The active slice combines typed nested arena provenance, actual-cleanup
invalidation checks, explicitly allocated List/Text/Map/Set, an arena parser,
and equivalent custom bounded bump ports in C/Rust/Go/Zig. The reference corpus
contains 223 inputs, including collisions, and each native implementation has
passed it independently. Permanent multi-engine parser/OOM regression coverage and arena ByteBuf passed
the combined full gate. No benchmark performance result is implied by that gate.

The benchmark collector now requires a separate checked whole-process peak RSS
observation using a native Linux wait4 launcher. It records source, compiler and
binary provenance and preserves the collector in each result directory. RSS
includes native/Node/Go runtime storage; it is not parser live heap. Historical
archives remain unchanged.

After the coherent hosted-arena slice passes its full gate and clean freeze:

1. Run the seven-variant correctness preflight, then a separately authorized
   quiet measurement window with RSS and independent result review.
2. Implement fixed-region allocation with explicit backing ownership, alignment,
   lifetime and reset rules. Freestanding support must retain the emitted-Wasm
   zero-import/no-memory-growth checks, not merely remove frontend restrictions.
3. Generalize allocation authority with explicit create/grow/release/reset
   contracts and lifetime substitution. Arena header routing alone is not a
   general allocator capability interface.
4. Add generic Map key policy dispatch with defined key ownership and consistent
   equality/hash semantics, preserving the existing Text-key APIs and benchmarks.
5. Run real ARM64 and ARM sanitizer validation after repository publication.

Workers own separate implementation/test files; one independent worker reviews
contracts and concrete changes. No performance claim follows from implementation
completion or focused correctness tests.


Hosted arena collections checkpoint: `/tmp/arena-collections-gate-2` completed
with exit 0 on the frozen source set. It passed 1,108 conformance cases, compiler
unit tests (471 methods discovered separately), 112 ASan/UBSan/LSan fixtures,
and 294 Direct/Clang differential rows representing 580 entry comparisons over
147 supported fixtures with none unsupported. All 46 pre-gate file hashes
matched afterward. Log SHA-256:
`7252a48c0457012fe8b63984d14b5a6ea3b6d1d72a38390f37ed81efad4a32b5`.
Report SHA-256:
`a65d3f87abb63f23911928fef6d150e02db37cc1cc879d2dde7337b8dad2d0d1`.
The earlier run was interrupted because the tool tracing sandbox prevented
LeakSanitizer from operating; its stale copied report is explicitly excluded.
The successful rerun asserted `TracerPid = 0`. Subsequent documentation status
updates and reference-port-only changes are separately identified and checked.


## Allocator foundations validation checkpoint

The frozen combined compiler gate at `/tmp/allocator-foundations-gate` exited 0:
1,129/1,129 checks, compiler units passed (501 methods discovered at freeze),
115 native sanitizer cases, 300 differential checks/598 entry comparisons over
150 supported fixtures, no unsupported fixtures. All 47 frozen file hashes
matched. Log SHA-256: `9cf2e34540de95f10df22b3723d26c8f9bfca1668ab2e3f608253b9a50903782`;
report SHA-256: `7dd132bdf5a3c068b04c95345b030cb7767c704550c9811dac192aaa097c6665`.
The later CI timeout configuration preserves the local 600-second default and
has two separately passing focused tests; it does not change generated code.
GitHub x64/ARM64 workflow validation is local/static only until first publication.

## Owning keys and incremental native builds checkpoint

Readonly `ref` parameters support owning-key policies without transferring or
destroying borrowed owners. Generic key Map/Set operations now consume inserted
keys and borrow lookup keys. Native builds compile and cache individual module
objects, retaining one shared runtime state and transactional cache publication
for verified combined-target output directories. Frontend checking and linking
still run; this is not incremental frontend compilation or LTO.

The frozen gate at `/tmp/owning-incremental-gate-2` passed 1,136/1,136 cases:
compiler units passed (527 methods discovered), 116 native sanitizer fixtures,
302 differential checks and 604 entry comparisons across 151 supported fixtures,
zero unsupported. All 33 source pins matched. Log SHA-256:
`082bb81235d2e2eedb3d543685d8622555f514facd17169b2c2b394ab2b087e1`;
report SHA-256:
`6ae66c9af4744e3e33fadbfefc86baa455192ad7ec4a7ace64d167892e64aecd`.
The earlier run failed one directory-preservation unit test; its evidence remains
at `/tmp/owning-incremental-gate`. The test was retained and cache publication was
fixed, with an additional recursive existing-cache rollback regression.

Standalone Wasmtime validated 10 variants and 60 calls in
`/tmp/wasmtime-owning-incremental-final`. Separate split-object native O0/O2 probes
passed ASan/UBSan/LSan outside ptrace. These are correctness checks, not timings.
The arena benchmark now records native cache receipts outside timed intervals
and labels repeated native builds as warm incremental compilation plus relinking.
Its unchanged parser workload does not directly exercise generic owning keys.

## Current optimization wave

Workers have implemented optional native Thin/full LTO, cached Direct Wasm slice
parameter descriptors, faster AST copying, structural lowered-IR verification,
and strict integer argument validation in the native/Node scalar host adapters.
The full integration gate passed on frozen sources; these remain performance
candidates until measured. The LTO default remains disabled.

The controlled [optimization benchmark](../reports/optimization-benchmark.md) compares
native none/thin/full within one snapshot and Direct baseline/candidate on
identical parser/library sources. It requires semantic preflight, frozen clean
sources, paired rounds, mandatory whole-process RSS and a quiet measurement
window. Previous results remain historical anchors.

Further foundations remain separate: incremental frontend dependency checking,
proof-backed bounds-check elimination, user-defined allocator implementations,
a broader explicitly unsafe C interoperability boundary, and real ARM64 CI
execution after publication. Threads, MMIO, assembly and capability syntax
conveniences are outside this optimization wave. No timing target or universal
memory-safety claim follows merely from these implementations.

Validation: `/tmp/optimization-foundations-gate-2` passed 1,136/1,136 cases,
compiler units (569 discovered separately), 116 native sanitizer fixtures and
302 differential rows / 604 entry comparisons across 151 supported fixtures,
zero unsupported. All 25 frozen source hashes matched. Log SHA-256:
`b5770ca13b61fc7c47a3a57223ffe7d4002bd5d99568a80596bfc17aa60d8da7`;
report SHA-256:
`336ed222cff1207eb611e9d242f7eea933d7a422d7a67271158b5eef54efa176`.
The first attempt was intentionally stopped after 14 seconds when independent
review found LLD invocation-name portability; no test result is claimed for it.
The fix preserves the invocation alias, hashes the resolved binary, and has an
actual symlink regression. Separate untraced optimized Thin/full LTO owner probes
passed ASan/UBSan/LSan with three calls each. Untimed five-variant parser preflight
passed 1,139 checked calls; clean-commit verification is required before timing.

Measured clean checkpoint `918bb13`: five paired rounds with 1,139 preflight
calls, 25 build samples, 105 execution samples, 90 checked warmups and five
mandatory RSS observations. Independent audit reproduced seeded order, hashes,
medians/ranges and paired statistics. Large-input paired median time ratios:
full native LTO 0.879 versus none, Direct first call 0.923 versus baseline;
Direct fourth call 1.016 shows no improvement. Full LTO warm build ratio 3.841
is the explicit trade-off, so LTO stays opt-in. AST-copy compile_path paired
median reductions were 17.81% and 18.78% on two programs; all exact IR comparisons
passed and the slow parser outlier was retained. Ranges cross no-change for
several comparisons; there is no universal speedup claim. See
[the archived results](../../benchmarks/optimizations/results/918bb13/NOTES.md).

## Warm-runtime experiment after 638735c

The next candidate fuses only immediate `try buffer_push(...)` in Direct Wasm.
It preserves operand order, full-buffer failure, offered-owner destruction and
normal error unwinding, while omitting the discarded success `!void` temporary.
A checked fourth-call medium parser counter probe removes 33,091 memory fills
(1,058,912 bytes); memory-copy counts are unchanged. This is operation-count
evidence, not a measured runtime improvement. Focused independent four-engine
contracts pass; the full gate and quiet paired measurements are complete.

A separate benchmark-only resident-input native adapter uses production split
module objects and emitter-derived private types. It includes a fresh Arena,
parse, summary and cleanup per call, excludes input loading and formatting, and
checks original errors, every report field and zero live owners outside timers.
It does not add a public aggregate/pointer ABI. CLI and resident metrics remain
separate. See [the resident contract](../reports/config-resident-benchmark.md).

The frozen `/tmp/warm-runtime-gate` passed 1,136/1,136 cases, compiler units
(586 discovered separately), 116 native sanitizer fixtures and 302 differential
rows / 604 entry comparisons over 151 supported fixtures, zero unsupported.
All 13 pre-gate source pins matched. Log SHA-256:
`f5aa27a795bce24de98dfd5eed8228ba60581d4bc669e7532d848c3d9dd3d080`;
report SHA-256:
`de999a79f02465f5259abbfe9910380e20d52123b3c95776e5cb595ad49e8755`.
Additional scratch probes checked pending-owner cleanup after a later argument
fails and stored/returned/equal non-try `!void` behavior on all four engines.
Internal error-result ABIs remain unchanged; public `!void` exports and function
pointer values remain unsupported. No-clock preflight checked 1,139 CLI calls
and 988 resident-input calls before the clean-commit measurement freeze.

Measured candidate 9978d44 is now experimental, not the default lowering. The
first five paired rounds showed a large-input first-call ratio 0.856 and
fourth-call ratio 0.963, but medium fourth-call ratio 1.114. A separate nine-pair
confirmation retained both datasets and reproduced medium regression (ratio
1.176) alongside large improvement (0.953). The final API defaults fusion OFF
and exposes `--wasm-fuse-try-push` only for explicit Direct Wasm experiments.
Function/error-result calling conventions remain unchanged. The flag boundary
and default/opt-in artifact identities passed integration validation.
The final gate passed 1,136/1,136 conformance cases, compiler units (590
separately discovered), 116 native sanitizer fixtures and 604 differential
entries across 151 supported fixtures. All ten frozen files matched.
Log SHA-256: `fc23b7ae7dedf821ba22f6e1a99256ae13b84900a349a14d374024cac83c5417`.
See the [complete experiment archive](../../benchmarks/optimizations/results/9978d44/NOTES.md).

Resident native results are separate from CLI timings. Same-mode baseline and
candidate generated C and ELF .text are byte-identical, yet one control median
moved by about 8.5%; it cannot establish a native compiler improvement or static
code-layout effect. Environment/runtime-address variation remains unproven.
No universal runtime improvement or memory-footprint reduction is claimed.


## Read-only helper returns

Read-only `ref` parameters can now back inferred-origin slice returns with
copyable elements. `core.text.as_bytes(ref Text)` and
`core.owned_list.len(ref List)` are shared readers (`len_readonly` until `len`
took a shared reference). Caller owners
and allocation domains remain pinned through helper forwarding and deferred
uses. Materialized/adapted argument storage cannot back an escaping result.
The internal slice ABI is unchanged; C const-array-field adaptation is explicit.

The full `/tmp/ref-return-views-gate` passed 1,141/1,141 cases, compiler units,
117 native sanitizer fixtures and 606 differential entry comparisons across
152 supported fixtures, zero unsupported. All 15 pre-gate file pins matched.
Log SHA-256: `55fb79ea76a7db92538273687d4c690cc2d949612224ff28ff73a9b0e3d3346a`.
Report SHA-256: `a0da43ec93aa580e9739865f5f6564ebb131a7141fac5015c75cacb6993fe2f3`.
Sixteen focused regression methods passed independently. No timings were run.

See [read-only library access](../reference/readonly-library-access.md). Generic borrowed
lookup results (`!ref V`) and reusable slices of owning elements were separate
follow-up slices; see the entries below. No threading or cross-thread safety claim is made.


## Shared borrowed lookup results

`ref T` and `!ref T` results now carry nonowning references with inferred backing
origins. Explicit `ref place` capture, dereference IR, immutable wrapper forwarding,
try/catch propagation and scalar-copy detachment work across all four engines.
Stored references, mutable wrappers, owner extraction, whole-wrapper pointer
printing/equality and public borrowed exports are rejected. No public ABI,
allocator policy or collection layout changed.

Map/KeyMap `get_ref` borrows values; `get_key_ref` borrows stored keys. Set/KeySet
`get_ref` borrows stored keys. Lookups allocate nothing, retain the containing
collection/domain roots and release query-key dependencies after the call.
Existing copy/consume APIs remain unchanged. See [docs/reference/borrowed-lookup.md](../reference/borrowed-lookup.md).

The full `/tmp/borrowed-results-gate` passed 1,146/1,146 cases, compiler units
(631 methods inventoried separately), 118 native sanitizer fixtures and 608
recorded differential entry comparisons across 153 supported fixtures, zero
unsupported. All 28 pre-gate file pins matched, independently audited.
Log SHA-256: `08faddedbdf7cef5d67371297d27062d3a0f142073e1fc522a42b506e0f17fc4`.
Report SHA-256: `b995d602a4a81ab32687108dea726b86fa8087dddf7a9b60b2af93785faf4f3e`.
Twenty-five independent focused methods passed; the split-native example also
passed ASan/UBSan/LeakSanitizer with stack-use-after-return checking. No timings
were run. Read-only owning-element slices are the following integration slice.


## Read-only owning-element slices

`[]T` now borrows admitted owning elements
without transferring their ownership. `List.as_slice`, helper returns, ranges,
shared element references and read-only traversal preserve backing roots and
nested allocation-domain dependencies. Computed traversal sources run once.
Mutable owning-element slices, owner extraction/copy and stored views remain
excluded. The descriptor layout and collection allocation policy are unchanged.

See [docs/reference/owning-slices.md](../reference/owning-slices.md). No benchmark or threading claim is made.

The full `/tmp/owning-slices-gate-2` passed 1,151/1,151 checks, compiler units,
119 native sanitizer fixtures and 610 differential entry comparisons across
154 supported fixtures, zero unsupported. All 26 pre-gate pins matched.
Log SHA-256: `a290751e0f3dd5887829e0f120c97cbe504e16ff667dfd42a1a4ffbbc037ea46`.
Report SHA-256: `1d28500ea1e8f6a9b85af1f3e10c9e92417c6d05564659c974944b8817854f4e`.
Seventeen independent focused methods passed; the split-native example passed
ASan/UBSan/LeakSanitizer with stack-use-after-return checking. The first run's
unit failures (stale admission expectations and a generated-C profile anchor)
are preserved at `/tmp/owning-slices-gate`; its failed report is explicitly named
`failed-run-report.json`. The corrected rerun had zero failures. No timings ran.

## Parsing reuse and borrowing measurements

An opt-in `ParseCache` now reuses unmodified parsed modules within a compiler
client session. Sources are reread and keyed by resolved path/content; cached
trees are copied before module resolution, checking or lowering. All semantic
checks still run. This is the first incremental-frontend prerequisite, not
incremental type checking or a measured compile-time improvement. See
[docs/internals/frontend-cache.md](../internals/frontend-cache.md).

The borrowing benchmark and standalone Wasmtime extensions are implemented
as a separate slice. The workload populates arena-backed owning Map/List values,
then performs repeated shared lookup, Text byte projection and owning-element
traversal. An allocation-effect check and live/bump invariants distinguish the
read phase from construction. Any cloning control deliberately performs extra
copy/allocation work; compile-time mutable exclusivity is not a runtime lock.
Benchmark readiness and measured speedups are separate milestones.

The frozen `/tmp/borrowing-foundations-gate` passed 1,151/1,151 checks, compiler
units (673 methods discovered separately), 119 native sanitizer fixtures and
610 Direct/Clang entry comparisons over 154 supported fixtures, zero unsupported.
All 14 frozen source hashes matched. Log SHA-256:
`b2879c6b9313a5bef7b64dbaf093dfade587d5d4ac8d298de14013ae4da9cc9f`;
report SHA-256:
`051eabc5cd8298c5c342ed4bc82db1e6ffbbcd6f3e82637a854367f8dad02044`.
Independent review rechecked the pins and counts before subsequent metadata-only
benchmark reporting changes. Those changes receive focused harness validation;
they do not alter compiler or workload behavior.

The untimed borrowing preflight checked 90 calls, including three warmups before
each fourth call, across Native, Direct Wasm and Clang Wasm. Its dirty-snapshot
evidence at `/tmp/borrowing-6955f61-verify/verification.json` has SHA-256
`299b1361150ddc181669aeb0ef16283460074caebc02da943e60e6a12952be7a`.
The new Wasmtime readonly group checked eight modules and 48 calls, including
binary input, bounded-memory OOM, recovery and zero-live checks. Its separately
audited dirty-snapshot report at `/tmp/wasmtime-readonly-6955f61/report.json` has
SHA-256 `919cbc0c73395a050187a485d1547d21f49bfd36f5169c5d1a1f7f95d38c66b4`.
The borrowing workload additionally passed an untraced native
ASan/UBSan/LeakSanitizer probe with repeated borrowed, copying and control calls.
Clean-commit verification is required before measurement; no new timings are
claimed. See [docs/reports/borrowing-benchmark.md](../reports/borrowing-benchmark.md).

The larger remaining foundations are user-defined allocator implementations,
an explicit foreign-code/unsafe boundary, semantic frontend dependency reuse,
and a threading/transfer/sharing memory model followed by runtime support.
Existing single-threaded borrowing does not by itself implement any of these.
Real ARM64 execution still requires the configured published-repository CI.

The subsequent user-cleared borrowing measurement at clean commit `b2743e5`
completed five paired rounds: 90 samples, 135 checked warmups and nine separate
peak-RSS observations. Independent review reproduced source/artifact hashes,
seeded order, summaries and report rendering. Borrowing won every fourth-call
pair across all three engines; first-call Clang Wasm favored copying, with no
causal explanation established. See the [archived evidence](../../benchmarks/borrowing/results/b2743e5/NOTES.md).
