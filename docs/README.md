# Documentation

Start with the [README](../README.md), the [language specification](../SPEC.md) and the
[roadmap](../ROADMAP.md). The [host contract](../HOST-ABI.md) covers Wasm and native hosts.
The [snapshot table](../README.md#which-checkout-has-what) identifies features
by revision. Use the reference for the checkout you build.

## Choose the right reference

- For current syntax and behavior, use the [specification](../SPEC.md) and [quick reference](reference/agent-quick-reference.md).
- To check which hosts ran an operation, read the [application matrix](status/production-readiness.md#general-purpose-candidate) and [#290 qualification record](status/qualification-290.md).
- For planned changes, start with the [design principles](design/full-language-spec.md#fit-with-the-language-principles) and [implementation plan](design/general-purpose.md). The [release checklist](design/full-language.md#ci-tree-check) explains how to verify one source tree.

## Work outside the checkout

1. [Install the toolchain](guides/local-install.md) and [create a project](reference/project-creation.md).
2. [Run the project](reference/project-entry.md), set [build defaults](reference/build-defaults.md) or name a file.
3. Add a [local collection](guides/local-dependencies.md) or [pinned Git source](guides/git-dependencies.md).
4. [Publish a local release](guides/local-registry.md) and [select a compatible version](guides/registry-versions.md).
5. [Exercise offline builds and permission checks](../applications/package_client/README.md).
6. [Run workspace commands](reference/workspace.md) with separate permissions and [check project changes in an editor](guides/editor-projects.md).

Use [byte snapshots](guides/snapshots.md) to check program output and
[benchmark a native program](guides/bench.md) from a terminal or editor.

## Start with a working program

| Task | Source | Contract |
| --- | --- | --- |
| Lend an interface and update the receiver | [Mutable dispatch](../tests/pass/dyn-mutable.crk) | [Shared and exclusive trait views](reference/borrowed-dispatch.md) |
| Transfer a signed value between tasks | [Typed channel](../tests/pass/sync-channel-typed.crk) | [Capacity, closure and failure](reference/sync.md) |
| Transfer a sensor reading | [Four-field messages](../tests/pass/sync-channel-records.crk) | [Record channels](reference/sync.md#four-field-records) |
| Sort by field order | [Records and enums](../tests/pass/traits-derived-order.crk), [generic records](../tests/pass/traits-derived-generic-order.crk) | [Deriving traits](reference/agent-quick-reference.md#generics-and-comptime) |
| Process JSON Lines in chunks | [Sensor input](../examples/json-lines-stream.crk) | [Reader limits](reference/json-children.md#reading-json-lines-in-bounded-space) |
| Report a bad decimal field | [Port validator](../examples/error-context.crk) | [Error details](reference/error-context.md) |
| Share a counter across workers | [Atomic operations](../tools/checks/wasm_thread_probe/spawn_atomic.crk) | [Clang and Direct Wasm workers](reference/wasm-workers.md) |
| Replay a simulation | [Round-robin scheduler](../applications/simulation/README.md) | [Deque storage](reference/deque.md) and [bitsets](reference/bitset.md) |
| Count CSV records by key | [CSV counts](../applications/csv_counts/README.md) | [Streaming CSV](reference/csv.md) |
| Process files concurrently | [File pipeline](../applications/file_pipeline/README.md) | [Guarded reads](design/threads-and-task-io.md#t3a-guarded-read-pairs) and [deadlines](design/threads-and-task-io.md#file-read-deadlines) |
| Echo a host-granted stream | [Typed connection](../tests/fixtures/stream-net.crk) | [TCP host and grants](../tools/connected_stream/README.md) |
| Compare vector lanes | [Float operations](../tests/pass/simd-float.crk) | [Float vectors](reference/simd-float.md), [integer vectors](reference/simd-int.md) and [masks](reference/simd-mask.md) |

## Language and library reference

Implemented behaviour, next to [SPEC.md](../SPEC.md).

- [Explicit allocator authority](reference/allocator-authority.md)
- [Quick reference for coding agents](reference/agent-quick-reference.md)
- [Parse HTTP requests and responses](reference/http.md)
- [Write fixed-length HTTP heads](reference/http-write.md)
- [Read fragmented HTTP heads](reference/http-stream.md)
- [Decode and encode chunked bodies](reference/http-chunked.md)
- [Preserve adjacent responses across reads](guides/http-exchange.md)
- [Extract a function](reference/extract-function.md)
- [Time zone transitions from explicit intervals](reference/timezone.md)
- [Unicode normalization and case mapping](reference/unicode.md)
- [Extended grapheme boundaries](reference/grapheme.md)
- [Calendar dates, Unix timestamps and fixed offsets](reference/calendar.md)
- [Write structured JSON Lines logs](reference/log.md)
- [Replay a property check](reference/property.md)
- [Generate missing trait methods](reference/trait-actions.md)
- [Extract a variable](reference/extract-variable.md)
- [Ordered maps](reference/ordered-map.md)
- [Sorted ranges and partition points](reference/search.md)
- [Translating typed errors](reference/error-translation.md)
- [Namespace import fixes](reference/auto-imports.md)
- [Missing match arms](reference/match-actions.md)
- [Double-ended queues](reference/deque.md)
- [Priority queues](reference/priority-queue.md)
- [Fixed-capacity bitsets](reference/bitset.md)
- [Streaming CSV](reference/csv.md)
- [Binary integer fields](reference/binary.md)
- [Arena collections](reference/arena-collections.md)
- [Hosted arenas](reference/arenas.md)
- [Scoped borrowed access](reference/borrowed-access-contract.md)
- [Shared borrowed lookup](reference/borrowed-lookup.md)
- [Fixed Wasm linear-memory budgets](reference/bounded-memory.md)
- [Buffer construction and element lifetime](reference/buffer-foundation.md)
- [Owned byte building](reference/byte-builder.md)
- [Native C imports and borrowed byte slices](reference/c-interop.md)
- [Collections and qualified imports](reference/collections.md)
- [Fixed-region arenas](reference/fixed-regions.md)
- [Freestanding Wasm and native objects](reference/freestanding.md)
- [Function effect summaries](reference/function-effects.md)
- [Concrete generic records and enums](reference/generic-data-contract.md)
- [Generic functions over concrete data](reference/generic-functions.md)
- [Runtime identity tokens](reference/identity-tokens.md)
- [Indexed collection changes](reference/indexed-collections.md)
- [Iteration protocol](reference/iteration.md)
- [Explicit key policies](reference/key-policies.md)
- [Collection operations and shared membership](guides/collection-operations.md)
- [core.map](reference/map.md)
- [Native allocator providers](reference/native-provider-runtime.md)
- [Operational contract: access, initialization, cleanup and failure](reference/operational-contract.md)
- [Buffers of owners](reference/owning-buffer-test-contract.md)
- [Read-only slices of owning elements](reference/owning-slices.md)
- [Generational pools](reference/pool.md)
- [Bounded channels](reference/sync.md)
- [HTTP client and server exchanges over a reusable connection](reference/http-exchange.md)
- [TCP reconnects and bounded dial retries](reference/tcp-client.md)
- [Outbound TLS with explicit trust on POSIX](../tools/connected_stream/tls.md)
- [UDP datagrams with one granted peer](reference/udp.md)
- [Single-use DNS lookup grants](reference/dns.md)
- [TCP grants, connection requests and exact transfers](reference/net.md)
- [Held file metadata and timestamps](reference/file-metadata.md)
- [Cooperative file locks](reference/file-lock.md)
- [Polling for directory and file changes](reference/watch.md)
- [Explicit child environments](reference/environment.md)
- [Two-stage Linux pipelines](reference/process-pipelines.md)
- [Process capture and wait budgets](reference/process.md)
- [Streaming JSON Lines](reference/json-children.md#reading-json-lines-in-bounded-space)
- [Decimal error details](reference/error-context.md)
- [Read-only library access](reference/readonly-library-access.md)
- [Resource profiles](reference/resource-profiles.md)
- [core.set](reference/set.md)
- [Stored views, slices 1 to 6](reference/stored-views.md)
- [core.text](reference/text.md)
- [UTF-8 validation](reference/utf8.md)

## Guides

How to use, build, test and measure Crank.

- [Benchmark measurement](guides/bench-measurement.md)
- [Calling Crank from C, Rust, Zig, Go and Python](guides/calling-crank.md)
- [Correctness CI](guides/ci.md)
- [Compiler guide](guides/compiler-guide.md)
- [Opt-in compiler phase profiles](guides/compiler-profile.md)
- [Native debugging with GDB](guides/native-debugging.md)
- [Wasm source debugging](guides/wasm-debugging.md)
- [Inspecting values without executing guest code](guides/debug-inspection.md)
- [Formatter (`crank fmt`)](guides/formatter.md)
- [Experimental MVP snapshot](guides/mvp-quickstart.md)
- [What a module offers (`crank api`)](guides/module-api.md)
- [Portability evidence](guides/portability.md)
- [Profiling](guides/profiling.md)
- [Versioning and release milestones](guides/versioning.md)

## Design

Decisions and proposals. A design can be ahead of the implementation.

- [Allocation domains: implementation boundary](design/allocation-domains-design.md)
- [Atomics and the memory model](design/atomics-design.md)
- [Windows target: core:dir and a target in the checker](design/windows-target-design.md)
- [Borrowed lookup results: proposed contract](design/borrowed-results-design.md)
- [C handles: owning a pointer from a C library (proposal)](design/c-handles-design.md)
- [Capability effects: enforced OS authority (design)](design/capability-effects-design.md)
- [Cleanup design: one rule for destruction, defer and drop](design/cleanup-design.md)
- [Closures design](design/closures-design.md)
- [Concurrency: structured tasks and cancellation (phase 4 design)](design/concurrency-design.md)
- [Core depth: derive, dyn, unsafe aliasing and Wasm threads](design/core-depth-design.md)
- [Threads, Wasm threads and I/O inside tasks](design/threads-and-task-io.md)
- [Parts of one slice for several tasks](design/parallel-parts-design.md)
- [Several child processes at once (approved)](design/parallel-processes-design.md)
- [Concurrency lessons from Erlang/OTP and Go](design/concurrency-lessons.md)
- [Design order, interface locks and diagnostic registry](design/design-order.md)
- [Distinct types: zero-cost nominal wrappers (design)](design/distinct-types-design.md)
- [Enforced permissions (design)](design/enforced-effects-design.md)
- [Enum variants with a text (parked)](design/enum-text-design.md)
- [Errors that carry data (design)](design/error-data-design.md)
- [Final syntax: one readable form for Crank 1.0 (proposal)](design/final-syntax.md)
- [Generics design: inference, integer parameters, dyn, closures, code size](design/generics-design.md)
- [Handles, boxes and stored views: design](design/handles-design.md)
- [Interop design, phase 5: full C interop and library packages at zero overhead](design/interop-design.md)
- [Keyed table hash: the seed of core maps (proposal)](design/keyed-hash.md)
- [Language direction: what to take, what to refuse, how to replace code step by step](design/language-direction.md)
- [Lean 4 as an out-of-band verification oracle](design/lean-oracle.md)
- [Memory design: allocators, bounds, profiles and failure](design/memory-design.md)
- [Module interfaces: check a module against its imports, not their source (design)](design/module-interfaces-design.md)
- [A private edit in 200 ms: a compiler session on the module store (design)](design/private-edit-design.md)
- [Numerics: integers, floats, conversions and SIMD (design)](design/numerics-design.md)
- [Explicit SIMD, first slice (proposal)](design/simd-first-slice.md)
- [Optional references: `Option(ref T)` (proposal)](design/optional-references-design.md)
- [Small integers: `i8`, `i16`, `u16` (design)](design/small-integers-design.md)
- [Syntax ergonomics: less to write, nothing hidden](design/syntax-ergonomics.md)
- [Text formatting and printing without hidden allocation](design/text-format-design.md)
- [Tooling design: the `crank` command, manifest, lockfile, profiles, tests, formatter and compiler library](design/tooling-design.md)
- [Typed errors](design/typed-errors-design.md)
- [Carrying valid text through types (design)](design/valid-text-design.md)
- [Unsafe memory model (design)](design/unsafe-model-design.md)
- [Views inside other values (design)](design/views-in-values-design.md)

## Compiler internals

How the compiler works, for contributors.

- [Compiler data layout for performance and self-hosting](internals/compiler-data-layout.md)
- [Sharing transitive checked dependencies](internals/dependency-summary-sharing.md)
- [Direct Wasm slice descriptor fields](internals/direct-slice-promotion.md)
- [Direct Wasm immediate try-push fusion](internals/direct-try-push.md)
- [C Emission Reuse Contract](internals/emission-reuse-contract.md)
- [Emitted C body reuse](internals/emitted-c-reuse.md)
- [Reusable frontend parsing](internals/frontend-cache.md)
- [Immutable analysis pilot](internals/immutable-analysis-pilot.md)
- [Incremental scalar-call reuse](internals/incremental-pass-reuse.md)
- [Incremental native object builds](internals/native-incremental.md)
- [Fresh resolver observations](internals/resolver-freshness.md)
- [Self-hosted lexer slice](internals/selfhost-lexer.md)
- [Bounded self-hosted parser](internals/selfhost-parser.md)
- [Semantic dependency identities and persistent session](internals/semantic-cache-foundation.md)
- [Syntax identity and immutable function snapshot foundations](internals/semantic-identities.md)
- [Direct Wasm scalar leaves in structural equality](internals/structural-equality-lowering.md)

## Status

What is complete, what is missing and how Crank compares.

- [Production readiness checks](status/production-readiness.md)
- [Completeness: what Crank needs before self-hosting](status/completeness.md)
- [Kernel suitability: what Crank needs to be a foundation for a project like Linux](status/kernel-suitability.md)
- [Language gaps: what Crank lacks to be a production systems language](status/language-gaps.md)
- [Parity audit: Crank against C, Rust, Go and Zig](status/parity-audit.md)
- [Safety review: what was attacked and what is left](status/safety-review.md)
- [Safety claim, threat model and attack method](review/README.md)

## Benchmarks and reports

Experiments and their measurements.

- [Borrowed access and explicit copying](reports/borrowing-benchmark.md)
- [Small compiler-style workload](reports/compiler-workload.md)
- [Arena configuration parser](reports/config-arena.md)
- [Configuration format](reports/config-format.md)
- [Hashed configuration parser](reports/config-hashed.md)
- [Native resident-input parser experiment](reports/config-resident-benchmark.md)
- [Controlled optimization comparison](reports/optimization-benchmark.md)
- [Owned packet report](reports/owned-packet-report.md)
- [Compile scalability experiment](reports/scalability-benchmark.md)
- [Persistent semantic-session experiment](reports/semantic-session-benchmark.md)
- [Semantic-session phase profiles](reports/semantic-session-profile.md)

## History

Kept for the record; not maintained.

- [Foundational implementation programme](history/foundation-execution.md)
- [Implementation decisions and verification](history/implementation-notes.md)
- [First public repository preparation](history/publication.md)
- [Roadmap history](history/roadmap-history.md)
