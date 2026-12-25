# General-purpose Crank implementation plan

Status: built.

- Built: G0 to G5, closed by the [#290 qualification](../status/qualification-290.md) on 2026-12-23.
  The [application matrix](../status/production-readiness.md#general-purpose-candidate) lists each
  workflow with its limit.

Approved scope, 2026-12-22. This extends the [language release plan](full-language.md). The
[specification](../../SPEC.md) defines available syntax. Entries here describe work and acceptance
tests. A passing example alone does not close a phase. Later work is in the
[roadmap](../../ROADMAP.md#phases-ahead).

## Design constraints

Keep one spelling for an operation. Use plain and qualified calls, statement
`if` and `match`, explicit `ref`, `mut`, `move`, allocators and host grants.
Inference can reconstruct compile-time arguments. It cannot introduce an
allocation, conversion, borrow, transfer or permission. Preserve typed errors,
last-use cleanup and traps without unwinding. Keep portable algorithms in
`base:` or `core:` and external integrations in pinned `vendor:` packages.
Every host-specific operation documents its grants and unsupported-target
behavior. Keep the existing interpreter, native C and both Wasm routes.

## Delivery order

Integrate by user workflow. Independent work may proceed in parallel in
isolated checkouts. Each row is a substantial promotion containing compiler
or library changes, tools, contracts, tests and a real consumer. Combine
ready rows when practical. Keep incomplete experiments out of the default
language. Record the commit and test evidence for each exit in the promotion.

| Batch | Implementation order | Required evidence |
| --- | --- | --- |
| 1. Everyday code | G1 local inference, ownership diagnostics and pattern handling together with G2 collections, text and structured data, G4 editing support and G5 consumers | Previously verbose calls type-check, ambiguous calls explain the missing fact, invalid loans still fail. Compare explicit and inferred specializations. Run collection and data-processing examples on four engines. |
| 2. Projects and dependencies | G3 project creation, workspace operations and dependency management, G4 navigation and migration, G5 package client | Starting outside this repository, create two packages, resolve, pin and build them, then repeat offline. Reject modified sources, conflicting versions and undeclared permissions. Exercise editor changes through the same configuration. |
| 3. Hosted applications | G2 networking, files, subprocesses, time and diagnostics, G4 debugging, G5 service and database | Run end-to-end workloads with bounded resources, failures and cancellation. Prove restricted grants deny new authority. Check supported combinations on Linux and Windows before macOS qualification. |
| 4. General-purpose release | Finish G4 tools and G5 applications, freeze the candidate and repeat G0 | Publish the matrix, test exclusions, known limitations, migration instructions, source identity and a clean installation walkthrough. Close only against one tested tree. |

## G0. Qualification throughout development

The existing [release checks](full-language.md#implementation-and-release-evidence)
remain mandatory. Capture Linux x64 and arm64, full Windows, Windows ARM64
team probes and macOS results. Review skipped operations, including cases
excluded before discovery. Check the five original showcases, worker
participation, refusals, cancellation, unused-team costs and artifact hashes.
Do not transfer results from a different tree or call queued jobs passes.

## G1. Predictable composition

1. Reproduce `option.map` with omitted types and an annotated result. Bind
   exact structural facts from runtime arguments and then expected results.
   Type closure parameters before inferring their return. Require one
   consistent solution. Exercise constructors, trait bounds, numeric
   literals, conflicts, module visibility and recursive definitions.
   Evaluate partial argument inference only where the boundary between
   type and value arguments is unique. Preserve explicit specialization.
2. Build an acceptance matrix for views in records, enums, options, typed
   results and collections. Track original storage through helpers and
   projections. Admit new cases only with a proved lifetime and exclusivity
   rule. Pair each success with a stale, conflicting or escaping loan.
   Explain the lender, conflicting use and last use at source level.
3. Extend nested pattern binding and exhaustiveness reporting. Bind once
   and check duplicates and moves. Evaluate guards against exhaustiveness,
   effect ordering and failed-arm cleanup before admitting any new syntax.
4. Give typed errors consistent context, caller-supplied storage, explicit
   translation and optional propagation locations. Keep normal builds free
   of implicit trace allocation. Test the original error and cleanup order.

## G2. Libraries that fit together

- Provide deques, priority queues, ordered trees, bitsets and generic
  algorithms with consistent iteration, capacity, failure and ownership
  conventions. Test empty, full, overflow, wraparound and allocation failure.
- Provide CSV and binary codecs, structured serialization, calendar dates,
  time zones, math and Unicode normalization, case mapping and grapheme
  boundaries. Pin data versions. Check malformed, partial and split input
  and exact output sizes. Avoid locale-dependent defaults.
- Add reusable socket lifetimes, UDP, granted name resolution and HTTP
  clients and servers. Use an established TLS provider with explicit trust
  configuration. Test retries, peer restrictions, deadlines and shutdown.
- Cover file locks, timestamps, metadata and watching. Compose subprocess
  pipelines, environment grants, arguments, configuration and structured
  logging. Test concurrent writers, closed peers, short writes and cleanup.
- Provide reusable test fixtures, property checks with deterministic replay
  and explicitly updated snapshots. Keep the core usable without host tools.

## G3. A reproducible project workflow

Make project creation and initialization safe in populated directories.
Share manifest lookup, entry selection, build profiles and workspace rules
across check, run, test, build, bench, doc and the editor. Keep single-file
commands. Support local, pinned Git and registry dependencies, version
constraints, add/update, offline cache and deterministic lockfile resolution.
Validate conflicts, cycles, content, licenses, permissions and unsafe policy
before use. Keep fetch and publication explicit. Test publication against a
local fixture registry including duplicate versions and interrupted updates.
Provide compatibility reports and an installation path outside the source tree.

## G4. Editing and debugging

Use compiler facts for automatic imports, missing match arms, trait stubs,
extract-variable and extract-function edits. Reject edits that change evaluation
order, ownership or authority. Surface inferred types, retained checks, loan
lifetimes and transitive permissions. Test cross-file changes and edits to
unsaved buffers. Add editor test and benchmark entry points.
Map native and Wasm breakpoints, frames and variable names to Crank sources.
Exercise inspection of records, options, errors, allocations and tasks.
Mark optimized-out values explicitly. Verify stepping and expression inspection
without rerunning user code or acquiring permissions implicitly.

## G5. Application acceptance

| Consumer | Scenarios to demonstrate |
| --- | --- |
| HTTP service | Concurrent requests, bounded parsing, graceful cancellation and access refusal |
| KV store | Writer contention, interrupted writes, repair, compaction and reopen |
| Package client | Resolve, update, inspect permissions and rebuild offline |
| CLI tool | Help, argument validation, config errors and deterministic exit status |
| Language server | Multi-file edits, incremental invalidation and stale diagnostic removal |
| Data pipeline | Chunked input, grouping, sorted results and backpressure |
| Wasm plugin | Capability isolation, import refusal, quotas and host errors |
| Simulation | Fixed time steps, resource reuse and deterministic replay |

Extend existing applications first. Keep a reproducible fixture, expected
output, failure case and resource limit for each. Record every workaround
with the underlying compiler, library or tool limitation and a regression.

## CI and promotion

- Integrate signed worker commits on a single candidate. Run focused tests,
  formatter checks, four-engine fixtures, documentation examples, the full
  compiler suite and changed-workload budgets locally. Compare the candidate
  and proposed merge trees. Submit one combined PR targeting dev.
- Let all active runs finish. Collect every failure, group common causes,
  reproduce locally, fix together and send one update. Never supersede a
  running batch. Use the existing focused Windows and Linux PR gates.
- Reserve full macOS runs for a consolidated platform-sensitive candidate
  or release checkpoint. Keep the existing scheduled coverage. Avoid
  per-worker dispatches and repeated retries when capacity is unavailable.
  Retry only affected infrastructure jobs on the frozen tree after the
  batch finishes. Keep missing platform evidence visible.

## After G0–G5

Phase A compares identical outputs, per-workload native instructions and
wall time against C, Direct versus Clang Wasm, compiler latency, memory,
binary size and competitor workloads. Publish raw results and dispersion.
Phase F follows A. Freeze the Python oracle, migrate lexer and parser first,
then semantics, lowering and emitters. Require successive reproducible builds
and matching diagnostics. See [the release gates](full-language.md#after-the-language-release).
