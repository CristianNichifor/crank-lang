# Module compiler parity with legacy sessions

Status: partly built.

- Built: `tools/bench/benchmark_edit_reuse.py` and `tools/bench/edit_stress.py` compare hosted module compilation with fresh and legacy builds. Benchmarks and profilers can use the strict source bootstrap independently of the legacy session.
- Not built: Replacement of the legacy native build API and retirement of the legacy sessions.

This inventory accompanies the edit workload comparison. The replacement under
test is a resident `ModuleStore` using `program_join` and `module_c`. It keeps
checked and lowered modules and C fragments for one entry. The hosted Linux
build watcher owns source validation and native output publication. Check watch
and the editor have their own store lifetimes and fallback behavior.

A successful incremental comparison requires a module answer and a matching
fresh answer. Compare canonical lowered IR where available and the complete C
bundle, including its manifest, header, entry unit and every module unit.
Compare diagnostics in source order, including their locations. Record module
checks and fragment hits separately. A correct whole-program fallback counts
towards diagnostic or output correctness and leaves incremental coverage open.

## Which callers can move

The only constructors outside tests are in the following tools and
inside the legacy sessions themselves. None is a standalone CLI build or
editor caller. The tools already expose separate module paths.

| Caller | Why it still constructs the legacy session |
| --- | --- |
| `tools/bench/benchmark_edit_reuse.py` | Compares C emission with and without unchanged-bundle reuse. Both baselines need their original cache behavior. |
| `tools/bench/edit_stress.py` | Replays the same edits against both legacy configurations and the module compiler. Replacing either baseline would lose an independent publication and fallback comparison. |
| `tools/bench/benchmark_semantic_session.py` | Measures semantic cache behavior, function replay, inspectable C compilation and artifact-only emission. Module lowering and C emission have separate report formats. Module counters cannot reproduce the legacy pass and function counts. |
| `tools/profiling/profile_semantic_session.py` | Profiles semantic compilation with verified discovery reuse disabled and records cache changes. The module profile verifies joined IR and records different work. |
| `tools/profiling/profile_emitted_c_session.py` | Records the cost of `CEmissionSession.compile` under its own schema. Substituting the module call would mislabel the measured operation. |
| `CEmissionSession` | Stages and publishes function entries with its emission transaction. Native builds also depend on runtime validation, artifact selection and build receipts. |
| `FunctionReuseSession` | The compiler bootstrap validates runtime ownership, thread affinity and compiler identity directly. Function and C reuse no longer construct a nested semantic session. |

The native `CEmissionSession.build` contract is exercised by tests including
`test_session_native_build.py`. No tool above uses that API for its timed
compiler requests. A hosted C comparison cannot establish equivalent native
artifacts, diagnostics or build time. Keep these tests and the independent
comparison arms until the corresponding contracts can be retired.

## Replaying both module emission contracts

Use an existing stress schedule to verify inspectable compilation on the
same edits as artifact-only emission. This example includes the scheduled
private and public edits, faults, repairs and reversals.

```sh
python3 tools/bench/edit_stress.py --output-dir outputs/module-stress \
  --seed 1 --steps 80 --verify-module-compile
```

The extra worker calls `ModuleEditSession.compile` once per state and checks
each joined IR against a clean lowering. Its complete ordered C bundle or
diagnostic must match the fresh worker. On successful requests, the modules
checked and reused and the fallback reason must also match the first
artifact-only replay. A failed or fallback request must leave the published
module state intact. The verifier reports successful whole-program fallbacks
separately from checked IR, and records eligible C body emissions and hits.

The extra replay runs once regardless of the number of timing rounds. Its
verification work is excluded from latency and memory comparisons. Inspect
`workers/module-compile.result.json` for individual results. Mismatches name
the first differing bundle component and keep the affected bundles in
`bundles/`. Use `--replay outputs/module-stress/schedule.json` with a new
output directory to reproduce the same edits.

## Checking scalar C exports during edits

Add `--scalar-exports` to the stress command above to append the same
unused C export to every version of the entry for every compiler arm.
The saved schedule includes the source change and selection. Replaying
that schedule needs no additional flag. A cold fallback fails this check.

`ModuleEditSession(scalar_exports=True)` admits entry functions taking
and returning C scalar values by value for lowering and hosted C emission.
The checker can reuse unchanged modules. Emission regenerates C bodies
for programs with exports.

For a wider hosted comparison, select `ModuleEditSession(entry_exports=True)`
instead. The entry may export functions returning void, typed errors or
values and may use slices, a leading Host or local C value records with
nested records and arrays. The ordinary checker validates each signature.
A layout without an export, opaque or pointer-bearing layouts, imported C
declarations, permissions tables and linked C inputs retain the whole-program
path. Default edit sessions remain unchanged.

The opt-in incremental Linux executable watcher uses this wider entry
mode when the entry also has a main function. An export-only library can select
`--native-artifact shared` in the same incremental watch mode. Native watch tests compare generated C, both
headers and executable behavior after edits to scalar and record exports.
They check that an invalid slice signature leaves the old publication
usable and that repairing it restores the expected header and behavior.

The aggregate fixture and a second entry with multiple exports exercise
the library name, ordered bundle, IR, failed edit and recovery contracts in
`tests/test_module_scalar_export_parity.py`. These checks cover source
generation only. Native linking and artifact publication remain separate.

## Checking scalar C imports during edits

Use `ModuleEditSession(scalar_imports=True)` for entry declarations of
external C functions with scalar arguments and a scalar or void result.
Choose one interface mode per session. The comparison checks the order of
foreign declarations, native target requirements and generated hosted C
across edits. It does not resolve or link the external symbols.

C declarations in dependencies, mixed imports and exports, permission
tables, linked C inputs and non-hosted emission still need the whole program.
The store also declines task and raw pointer uses when a foreign function
is present, including uses in unchanged dependencies. A conservative
source scan can decline a program because a pointer spelling occurs in a
comment. See `tests/test_module_foreign_edits.py` and
`tests/test_module_scalar_import_discovery.py`.

## C emission shared by both implementations

`crank_lang/backends/c/emission_fragments.py` owns the C bundle type, content
digests, fragment recording and the request-local transaction. The module
compiler supplies its own recorder and keeps the selected fragments after
successful generation. The legacy `emitted_c` module re-exports the public
`CEmission` result and extends the transaction with function generation keys, hit counts
and environment invalidation.

Regression clients use `compiler_bootstrap.py`. A compatibility test
exercises the former launcher. Both emission and semantic comparisons use
`semantic_dependencies.manifest_still_holds` to recheck the manifest.
The strict worker tests verify that lowering,
compiling and re-emitting a module can finish without importing any of the
three legacy session implementations. The fresh compiler oracle and digest
helpers live in `tools/bench/edit_support.py`. Legacy comparison arms still
exercise the legacy session implementations independently.

## Publication after an interrupted request

`test_module_emission_isolation.py` compares a repaired emission with a
fresh compiler. A failed emission leaves the previous function digests
unchanged. If a newer check starts, the earlier emission cannot publish
its kept fragments, even when the new check fails. This covers sequential
requests that supersede one another. It does not establish thread safety.

Native watch also rereads watched inputs before publishing builds with
foreign objects, bitcode or headers. The extra reads cover replacements
that preserve timestamps and sizes while the linker is working. The
Linux link regression in `test_build_watch.py` checks the prior executable
and receipt after interruption and compares repaired output with a fresh
build. The backend validates explicit foreign inputs even on a module cache hit.

A hosted Linux watch can check entry exports together with C function
imports in the entry and private declarations in dependencies. In addition
to scalar parameters, the watch accepts read-only and mutable numeric
slices with scalar or void results. The
[native buffer example](../../examples/native-c-buffers/main.crk) exercises
this interface. Boolean and record slices still use ordinary checking.
A provider can come from an explicit object, bitcode file, link library
or pinned C input manifest. The watcher rechecks the manifest and lock
even when all modules are reused. A header alone provides no definitions. The backend still checks declared
prototypes against headers, stages provider inputs and links the current
build. Linked projects with permission tables, unsupported pointer or task
uses, conflicting C symbols and exported layouts in dependencies retain
whole-program checking.
The watch policy is separate from the individual `ModuleEditSession` modes.

Native watch keeps the input path spelling through a directory symlink
followed by `..`, as the object and bitcode readers do. A retarget can
therefore select a different object even if the two files have equal bytes.
The watch also records the library file selected for `--link-library` and
the system libraries of a C input manifest. Explicit link options trigger
the extra content check before publication. The manifest case covers
replacement of the selected library with a different file stamp.

If a selected library disappears, watch continues to observe its last path
even when the driver selects a static archive instead. Restoring the shared
library triggers a fresh lookup. The driver still chooses each link input.

For both fresh and incremental builds the watcher records the bytes read
from each selected C runtime header, including the separately linked stack
watch and conditional float formatter. Before publication it verifies their
contents even if metadata remained unchanged. Reading two versions of a
header in one attempt also forces a retry. Restoring a missing header wakes
the watcher without editing a source. Each attempt drops headers it no longer
reads. This covers runtime data only. Restart after a Python compiler change.

Watch also tracks the Clang path selected on PATH, its resolved location
and file metadata. This catches replacement, disappearance and recovery
without reading the compiler binary on each poll. For named Linux system
libraries the watcher asks Clang for search directories once per build.
It watches missing candidates before the first existing file in up to 64
advertised absolute directories per filename. Installing a missing library
or adding an earlier match there can wake the build. The driver still
selects the input. Polling does not invoke Clang. A macOS SDK stub that
was missing during lookup is also watched.

An executable change that preserves all observed metadata, a change to a
tool that Clang invokes, or a library outside the observed directories can
still require a new invocation. Shared library watch on hosted Linux stages
the build receipt with the other artifacts. The installer uses hard links
to keep the previous files until replacement succeeds. The test in
`tests/test_shared_build_watch.py` exercises failure while creating the
receipt, edit recovery and removal of stale bindings. The installer assumes
one writer and offers rollback for synchronous failures. Individual file
replacements do not provide a snapshot to concurrent readers.

The Linux shared library comparison in `tests/test_native_shared_parity.py`
builds each revision into both an existing directory and a fresh one. C
and Python clients call the exported function in separate processes after
an imported body edit, an export rename and a reversal. The test compares
interface files and symbols and checks each library against its own build
receipt. It also checks that a staged foreign object link failure leaves
the previous library usable and publishes no library to a fresh directory.
Both sides use ordinary CLI builds. This covers publication independently
of incremental executable watch.

## Contract mapping

| Legacy evidence in `tests/` | Module evidence | Remaining coverage |
| --- | --- | --- |
| `test_semantic_session.py`, `test_incremental_functions.py`, `test_session_parse_reuse.py` | `test_module_store.py` checks private and public edits, imported facts, permissions, source order and same-size, same-time changes against the ordinary checker. `test_program_join.py` compares lowered IR and C, checks edit reversal and counts which modules lower again. `test_module_c.py` compares warnings, diagnostics and complete C bundles across edits and repairs. | Function-level recheck and pass-skip counts belong to the legacy replay implementation. Measure module work and elapsed time on the same workloads before retirement. |
| `test_session_scan_reuse.py`, `test_session_frozen_parse.py`, `test_session_parse_bound.py`, `test_parse_cache_misses.py` | `test_module_store.py` exercises changed naming, source bytes and import resolution. `test_check_watch.py` checks that retired modules leave the resident store. The new `test_module_session_contracts.py` checks removal of retained source text, checked modules and emission records. | Freeze/thaw, copy counts, corrupt serialized parses and the parse-cache capacity formula describe the retired representation. The independent disk cache tests in `test_module_cache.py` retain their own storage contract. |
| `test_session_eviction.py`, `test_session_retention.py`, `test_session_request_release.py` | `test_module_session_contracts.py` removes and restores an import, checks that the active records are evicted and the module is rebuilt using its stable number. `test_check_watch.py` covers replacement of a crowded store. `test_lsp_store.py` checks editor store bounds. `test_module_loader_lifetime.py` and `test_program_join.py` cover compiler object lifetimes and collection around requests. | Single-entry eviction substitutes for multi-invocation LRU in this arm. `test_module_edit.py` checks that joined IR and replaced stores can be collected, and that closing the session releases retained modules. Long-running memory behavior still needs separate measurement. |
| `test_published_session.py`, `test_semantic_session.py`, `test_emitted_c_reuse.py`, `test_emitted_c_bundle_reuse.py` | `test_module_c.py` exercises source failure and repair. `test_module_session_contracts.py` injects a failure after bundle generation, checks that C cache publication has not advanced, retries the edit and checks that mutating returned C dictionaries cannot corrupt a later answer. `test_build_watch.py` covers native artifact publication and repair. | The C fragment publication boundary is separate from semantic module checking. Checks can retain useful dependency work from a failed request. The legacy generation, immutable returned IR, clear/close, nested requests, executable identity and whole-bundle reuse contracts remain uncovered by a bare module store. `program_join.join` shares kept nodes and its verifier detects mutation. |
| `test_session_query_graph.py`, `test_emitted_fragment_queries.py`, `test_fragment_digests.py`, `test_function_content_facts.py` | `test_program_join.py` plants stale IR and missing specialization or record information. `test_module_c.py` exercises read tracking, invalidation of callers and side outputs, removed fragments and stale-text controls. `test_module_schedule.py` checks ordering, repeatable edits, failure and lost workers for the scheduled checker. | Exact demand-graph shape and provenance of cached summaries are specific to legacy replay. Keep the tests for shared emission transactions, canonical content and read tracking while their helpers are still in use. |
| `test_discovery_reuse.py`, `test_resolver_freshness.py`, `test_session_native_evidence.py` | `test_module_store.py` covers imported-file symlink retarget, shadowing, import additions and removals, lock changes and target-sensitive fallback. `test_check_watch.py` and `test_build_watch.py` reject answers overtaken by source changes. | A store resolves its entry at construction. The benchmark adapter reacquires the entry on each request. `test_module_entry_alias.py` retargets a symlink between identical entry files with different imports, checks the new fault against a fresh compile, then verifies repaired and reverted IR and C. Other hosts must resolve their own entry paths. Strict compiler and backend-file identity across requests and the legacy discovery-record interface have no equivalent in this arm. |
| `test_session_native_build.py` | `test_build_watch.py` exercises native execution, executable replacement, dependency edits, source drift during linking and recovery from source and linker errors. | The [native recovery replay](../reports/build-watch.md#native-recovery-after-a-public-edit) checks dependency and output digests through a stale caller, repair and reversal. Shared watch has a separate client comparison. The full object reuse contract still needs evidence when its callers migrate. |
| `test_session_connected_fixture.py`, `test_session_aggregate_fixture.py`, `test_session_function_copies.py` | `test_program_join.py` covers multiple copies and their declaration locations. `test_module_c.py` exercises records, arrays, trait implementations and generics. `test_module_fixture_parity.py` compares the connected fixture with fresh C bundles and Direct Wasm bytes across a body edit and reversal. It checks fallback, diagnostics and recovery when the aggregate fixture adds a C export. | `test_module_closure_copies.py` and `test_module_mutable_copies.py` check sibling callers, edits and reversals against fresh IR and C. The aggregate fixture uses the whole program by default and has a separate scalar export trial. |
| `test_semantic_session_benchmark.py`, `test_semantic_session_profile.py`, `test_emitted_c_session_profile.py`, `test_emitted_c_comparison.py`, `test_function_reuse_benchmark.py` | The paired edit benchmark and stress replay exercise the replacement on their existing workload. | The [module profiles](../reports/semantic-session-profile.md#module-compiler-profiles) and [C benchmarks](../reports/semantic-session-benchmark.md#module-compiler-measurements) support opt-in comparison. The [semantic benchmark](../reports/semantic-session-benchmark.md#module-lowering-without-c-emission) also compares module lowering with fresh checking. Legacy metrics still have callers. |

The focused module evidence also includes `test_module_faults.py` for repeated
faults and repair, including exact diagnostic parity in randomized edits.
Scheduled checking and editor buffer recovery provide evidence for those
entry points. The hosted edit benchmark should identify its own module and
fallback answers.

## Lifetime of generated C

A successful IR-only edit releases digest entries for functions no longer
present in the joined IR. The adapter stages the new digest table before
copying an owned result, so a failed copy leaves the prior one intact.
The fragment recorder can reuse a previous native name scan only when
the names agree and the fragment was reused. Re-emitting a caller after
a dependency changes can alter the text even when its key stays the same.

Each module store can keep up to 1 MiB of reused C body strings unpacked.
New bodies stay unpacked until first reuse. The budget limits repeated
decompression work and does not cap total store memory.

## Results across requests

The benchmark adapter's `lower` and `compile` methods normally return read-only
IR that can share nodes with retained modules. Callers that mutate the result
can request `owned_ir=True`. The adapter copies joined IR before publication.
A failed copy leaves the previous generation available for retry. A fresh
fallback already owns its tree. The mutation and failure tests in
`test_module_edit.py` cover this opt-in contract. Default benchmark timings
exclude the copy.

A close or a successful nested request supersedes a pending request, even
when both started cold. The older request can return its result but cannot
publish its store or counters over the new state. A successful fresh fallback
updates the counters and leaves the previous module store intact. A failed
nested request leaves the outer request eligible to publish. Closing releases
the store and permits a cold restart. These rules cover reentrant calls in
one worker. They provide no synchronization between threads.
`test_module_edit_lifetime.py` also retains an owned result across a failed
copy and retry and checks that the replaced store and module are collectible.

On Linux, `test_build_watch.py` checks object keys and reuse for a private
dependency edit and reversal, source and executable digests on each build,
and the edited output against a fresh native build. Only the edited module
needs a new object. Reverting uses all original keys. The raw
`module.ir.json` files can differ between these paths, so the comparison
covers generated C, layouts and executable behavior without establishing
identical serialized IR. For example, a clean build records whole-program
analysis counters that a join does not calculate. The clean IR and C verifiers
use the store's test selection, so an entry with test blocks can be checked
both as a native watch build and as a test program.

The native watch test moves a declaration without editing its body, edits
the body and then reverts both changes. It compares emitted C symbol names
and the debugger's function and binding locations against a fresh build.
The same comparison covers fallback for a cross-module deadline. Release
builds retain the symbol names and omit the debugger map. The tests cover
hosted Linux executables. See the shared library tests above for changes to a library interface.

The [Linux x86-64 unit run](https://github.com/CristianNichifor/crank-lang/actions/runs/52131080908)
also exercised foreign bitcode replacement under ThinLTO. That run used
the ordinary compiler. Replacing only the bitcode with invalid input reports
E321 and preserves the previous executable and receipt. After repair, the
program output, generated C files and bitcode digest match a clean build.

The editor test in `test_lsp_dependencies.py` opens an importer and its
dependency, moves the declaration in memory and temporarily breaks its
syntax. It moves the import and call during the error, repairs the dependency
and closes the buffer. At each step it checks definition and reference
ranges against explicit source positions and a server with no module store.

In `test_specialization_fact_invalidation.py`, an imported function changes
which input backs its result. Its declaration digest and the calling generic
instance stay stable. The incremental caller's inferred origin changes from
the first argument to the second, matching clean module and whole-program
analysis. Reverting restores the original facts. This exercises module
invalidation. Reusing an individual specialization still requires tracking
these reads and the other inputs to the instance.

## Changing dependencies and generated copies

A cached transitive import list may include files that are no longer part of
the project. The module store refreshes direct imports first and compares
their current reach with the previous reach before consulting saved warning
sources. This lets a caller drop a dependency even when its file has already
been deleted. The tests cover the resident store, scheduled checks, persisted
warnings and editor buffers.

Two sibling modules can instantiate the same generic mutable iterator
function with different argument types. When keeping lowered modules, the
compiler assigns each copy a number derived from the generic declaration
and the concrete arguments. Both siblings can then share a single copy
after an edit makes their types agree. Ordinary builds continue to number
copies in discovery order.

## Fallback classification

| Class | Reproducer or boundary | Treatment |
| --- | --- | --- |
| Invalid or incomplete inputs | `test_module_c.py::test_invalidation_and_recovery_match_a_clean_build` covers parse and type errors, missing imports, unreadable sources and denied permissions. `test_module_schedule.py` covers import-cycle diagnostics. | Compare the fallback diagnostic with the ordinary compiler and keep checking after repair. Charge the fallback to that request. |
| Valid C interop and native-only inputs | `tests/fixtures/session_aggregates/main.crk` has an `export extern "C"` declaration and by default requests the whole program with reason `C interface`. `test_module_store.py::test_a_type_of_the_native_target_below_needs_the_whole_program` covers target-specific native types. | Preserve the fixtures and keep the whole-program path. The [scalar trial](#checking-scalar-c-exports-during-edits) tests the aggregate fixture separately. |
| Valid source needing whole-program facts | `ModuleStore` explicitly declines owning closures, target-specific files, cross-module task and arena relationships, and some permission-sensitive task deadlines. Tests for target files, task arenas and cross-module deadlines live in `test_module_store.py` and `test_build_watch.py`. | Record the actual refusal reason and preserve the ordinary answer. Support for nearby cases, such as typed channels or a deadline checked in its own module, must be counted separately. |
| Join limitations after successful checking | `test_program_join.py::test_what_cannot_be_joined_is_counted_and_gives_no_program` plants a growing copy chain. Join guards also cover copies requested outside a function, incompatible data copy owners, the arena-pass answer and module-name collisions. | A checked store can still need fresh lowering and emission. Record the join reason and pin a reproducer when a valid workload reaches it. The planted chain tests the guard. |
| Host or option exclusions | `build_watch.py` restricts its module path to hosted Linux executable and shared builds with supported options. Linked projects with permission tables, several verifier and I/O options and multiple compiler jobs take the ordinary path. | Compare them through the supported entry point when migrating their callers. A fallback on every request provides no replacement performance evidence. |

Removal of a legacy caller needs evidence for the contracts it depends on,
including supported native outputs, failed request recovery, and incremental
work and memory on its workload. Keep fallback reproducers and caller-specific
tests until each gap is resolved.
