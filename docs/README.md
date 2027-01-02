# Documentation

Start with the [README](../README.md), the [language specification](../SPEC.md) and the
[roadmap](../ROADMAP.md). The [host contract](../HOST-ABI.md) covers Wasm and native hosts.
The [snapshot table](history/snapshots.md) lists what earlier revisions added.
New to Crank? Take the [language tour](guides/language-tour.md).
Use the reference for the checkout you build.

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
| Filter and project JSON Lines | [JSON Lines query](../applications/jsonl_query/README.md) | [Bounded line reader](reference/lines.md) |
| Count CSV records by key | [CSV counts](../applications/csv_counts/README.md) | [Streaming CSV](reference/csv.md) |
| Process files concurrently | [File pipeline](../applications/file_pipeline/README.md) | [Guarded reads](design/threads-and-task-io.md#t3a-guarded-read-pairs) and [deadlines](design/threads-and-task-io.md#file-read-deadlines) |
| Echo a host-granted stream | [Typed connection](../tests/fixtures/stream-net.crk) | [TCP host and grants](../tools/connected_stream/README.md) |
| Compare vector lanes | [Float operations](../tests/pass/simd-float.crk) | [Float vectors](reference/simd-float.md), [integer vectors](reference/simd-int.md) and [masks](reference/simd-mask.md) |

### Choose a feature

| Goal | Start here | Boundary |
| --- | --- | --- |
| Understand a diagnostic | [`./crank --explain E172`](reference/diagnostic-explanations.md) | Add `--json` for editor integration. Some codes have several meanings. |
| Find a retained bounds check | `./crank --explain-checks FILE --json` | Reports native element accesses. The [source-shape inventory](../tools/checks/rule_inventory/README.md) compares equivalent programs across spellings. |
| Exchange HTTP messages | [HTTP client and server](../applications/http_pair/README.md) · [Split reads](guides/http-exchange.md) | The loopback pair uses fixed lengths. [Chunked decoding](reference/http-chunked.md) requires explicit chunk and body limits. |
| Check output and measure a program | [Snapshots](guides/snapshots.md) · [Benchmarks](guides/bench.md) | Snapshot updates are explicit. Benchmarks time repeated process executions after one native release build. |
| Write structured events | [JSON Lines logs](reference/log.md) · [Calendar](reference/calendar.md) | Supply the output buffer and choose a sink. Calendar conversion supports UTC and fixed offsets. |
| Reproduce a failed property | [Deterministic replay](reference/property.md) | Keep the seed and trial index to run one case again. |
| Queue work with fixed storage | [Deque](reference/deque.md) · [Priority queue](reference/priority-queue.md) | The deque stores copyable values. The priority queue accepts owners and pops the smallest item first. |
| Track membership by index | [Bitset](reference/bitset.md) | Choose an exclusive upper bound at creation. Iterate in ascending order. |
| Read from memory, a file or stdin | [Caller-owned sources](reference/io-source.md) · [Configuration checker](../applications/config_check/main.crk) | Use a nonempty destination and consume the returned prefix before the next read. |
| Read a stream a chunk at a time | [Read and consume callbacks](../tests/pass/io-chunks.crk) · [Gzip](../applications/gzip_tool/main.crk) | [`core:io_chunks`](../core/io_chunks.crk) borrows nonempty scratch space. A zero-byte read delivers one final empty slice to the consumer. |
| Read bounded lines from a file or stream | [Line reader](reference/lines.md) · [Log summary](../applications/log_summary/README.md) | Reuse one buffer and continue after an overlong line. |
| Decode a byte stream | [CSV counts](../applications/csv_counts/README.md) · [Binary integers](reference/binary.md) | CSV fields can span chunks. Binary reads and writes take byte offsets and check space before access. |
| Divide a runtime-sized range | [Bounded worker batches](reference/work.md) | Each worker claims chunks until the range ends or the caller cancels. Join the tasks before using their results. |
| Share data between tasks | [Typed channel](reference/sync.md) · [Task example](../tests/pass/sync-channel-typed.crk) | One to eight senders and one receiver exchange scalars, four-field records or fixed-width blocks. Capacity is fixed. |
| Run I/O inside loops and helper functions | [Concurrent I/O](design/threads-and-task-io.md#user-defined-io-tasks) | Native network tasks can suspend inside a helper. Both Node Wasm emitters support dedicated lanes for these tasks. |
| Mix reads, writes and syncs on independent files | [Parallel file I/O](design/threads-and-task-io.md#parallel-file-io) | Use `--parallel-io --threads 2` for groups of 2 to 32 on hosted native Linux, macOS or Windows. Check file stability, exclusive output access and independent storage budgets first. |
| Read two to eight files concurrently | [Guarded reads](design/threads-and-task-io.md#t3a-guarded-read-pairs) | Opt in with `--parallel-file-reads --threads 2` on hosted Linux, macOS or Windows with stable files. |
| Write to independent files | [Guarded writes](design/threads-and-task-io.md#guarded-writes) | Use `--parallel-file-writes --threads 2` for eligible literal writes only when storage and failure budgets are independent. |
| Submit native jobs from C | [Scoped team example](../tools/checks/native_team/README.md) | C11 hosts on POSIX and Windows can submit, cancel and join bounded batches of scalar calls to a pure Crank export. |
| Limit a wait for input | [File read deadlines](design/threads-and-task-io.md#file-read-deadlines) | Use `--file-read-deadlines` alone for eligible single reads or combine it with `--parallel-file-reads --threads 2` for a checked group. A syscall can outlast the deadline. |
| Compare and hash records | [Generic bounds](reference/generic-data-contract.md) · [Derived hashing](reference/derived-hash.md) | Field-derived ordering and hashing require equality and matching field implementations. |
| Write a line of text | [One call](reference/format-write.md) | The format is a literal, checked when compiling. The target is a buffer or caller storage. |
| Print a record or enum | [Derived descriptions](reference/derived-describe.md) | Each field needs a compatible description. The caller supplies writer scratch space. |
| Locate a configuration error | [Error context](reference/error-context.md) · [Validator](../examples/config-location.crk) | Lines and byte columns start at one. The absolute byte offset starts at zero. |
| Validate UTF-8 across chunks | [Streaming validator](reference/utf8.md#validate-a-stream-and-count-scalar-values) · [Count example](../examples/utf8-count.crk) | A split sequence can continue in the next chunk. Finish the stream to detect incomplete input. |
| Work with C | [Imports, headers and callbacks](reference/c-interop.md) · [Calling Crank](guides/calling-crank.md) | Foreign code is trusted. Pointer operations and C calls require lexical `unsafe`. |
| Build a kernel | [Freestanding profiles](reference/freestanding.md) | Native relocatable objects or host-independent Wasm, subject to the profile checks. |
| Control allocation | [Arenas](reference/arenas.md) · [Native providers](reference/native-provider-runtime.md) | The allocator is explicit. Each owner must fit within its storage lifetime. |

### Applications

- [Crank HTTP service](../applications/crank_http/README.md) with persistent JSON requests over a granted TCP stream
- [HTTP service](../applications/http_service/README.md) that keeps JSON items in a file for thousands of clients at once
- [Linux HTTP reactor](../applications/reactor/README.md) with Crank workers, a C11 host and a Go PostgreSQL adapter
- [HTTP client and server](../applications/http_pair/README.md) with an explicitly granted loopback connection
- [HTTPS get](../applications/https_get/README.md), which fetches one page over TLS, native Linux only
- [JSON service](../applications/json_service/README.md) with session-local resources
- [File pipeline](../applications/file_pipeline/README.md) with scoped parallel scans
- [Mini Lang](../applications/mini_lang/README.md), a bounded postfix interpreter
- [Orbit atlas](../applications/wasm_lab/README.md), an offline Julia set explorer with two Wasm backends
- [Graph analyzer application](../applications/graph_analyzer/README.md)
- [Log summary application](../applications/log_summary/README.md)
- [Link check application](../applications/link_check/README.md), native and as a WASI module with one folder
- [File search application](../applications/search/README.md), native and as a WASI module with one folder
- [Key-value store application](../applications/kv/README.md), a store in one file that survives a crash
- [Formatter application](../applications/formatter/README.md), `crank fmt` as a program in Crank
- [Build tool application](../applications/build_tool/README.md), which runs several commands at once with `--jobs`
- [Type checker application](../applications/type_checker/README.md) for a small language, built like a compiler
- [Doc site application](../applications/doc_site/README.md), a folder of Markdown to a static site with a report of dead links
- [Table store application](../applications/table_store/README.md), ordered tables in one file, with batches that apply wholly or not at all
- [SQLite store](../applications/sqlite_store/README.md) and [persistent documentation index](../applications/doc_site/README.md#persistent-page-index) using the optional [SQLite library](../libraries/sqlite/README.md) on native Linux, macOS and Windows x64
- [Gzip application](../applications/gzip_tool/README.md), which compresses and expands files with bounded memory

## Language and library reference

Implemented behaviour, next to [SPEC.md](../SPEC.md).

### Language

- [Quick reference of the syntax](reference/agent-quick-reference.md)
- [Readability tasks for people and coding agents](guides/readability.md)
- [Access, initialization, cleanup and failure](reference/operational-contract.md)
- [Modules: collections and qualified imports](reference/collections.md)
- [Generic functions over concrete data](reference/generic-functions.md)
- [Concrete generic records and enums](reference/generic-data-contract.md)
- [Iteration protocol](reference/iteration.md)
- [Borrowed dispatch](reference/borrowed-dispatch.md)
- [Deriving a hash from fields](reference/derived-hash.md)
- [Describing records and enums](reference/derived-describe.md)
- [Writing text with `format.write`](reference/format-write.md)
- [Translating typed errors](reference/error-translation.md)
- [Function effect summaries](reference/function-effects.md)
- [Wrapping and saturating arithmetic on integer vectors](reference/simd-int.md)
- [Elementary functions: powers, logarithms, trigonometry, rounding](reference/math.md)
- [Floating-point vectors](reference/simd-float.md)
- [Lane masks for SIMD vectors](reference/simd-mask.md)
- [Checked vector loads and stores](reference/simd-slice.md)
- [Native C imports and borrowed byte slices](reference/c-interop.md)
- [Freestanding Wasm and native objects](reference/freestanding.md)
- [Resource profiles](reference/resource-profiles.md)

### Storage and ownership

- [Explicit allocator authority](reference/allocator-authority.md)
- [Native allocator providers](reference/native-provider-runtime.md)
- [Hosted arenas](reference/arenas.md)
- [Fixed-region arenas](reference/fixed-regions.md)
- [Arena collections](reference/arena-collections.md)
- [Fixed Wasm linear-memory budgets](reference/bounded-memory.md)
- [Owning a single value](reference/box.md)
- [Optional values](reference/option.md)
- [Buffer construction and element lifetime](reference/buffer-foundation.md)
- [Buffers of owners](reference/owning-buffer-test-contract.md)
- [Read-only slices of owning elements](reference/owning-slices.md)
- [Shared borrowed lookup](reference/borrowed-lookup.md)
- [Scoped borrowed access](reference/borrowed-access-contract.md)
- [Read-only library access](reference/readonly-library-access.md)
- [Stored views](reference/stored-views.md)
- [Runtime identity tokens](reference/identity-tokens.md)
- [Generational pools](reference/pool.md)

### Text and data

- [`core:text`](reference/text.md)
- [UTF-8 validation](reference/utf8.md)
- [Unicode normalization and case mapping](reference/unicode.md)
- [Extended grapheme boundaries](reference/grapheme.md)
- [Byte regular expressions](reference/regex.md)
- [Owned byte building](reference/byte-builder.md)
- [Binary integer fields](reference/binary.md)
- [Streaming CSV](reference/csv.md)
- [Read lines with bounded storage](reference/lines.md)
- [Read from a caller-owned source](reference/io-source.md)
- [Write to a caller-owned sink](reference/io-sink.md)
- [JSON: children of a value, and JSON Lines in chunks](reference/json-children.md)
- [Writing JSON containers from UTF-8 strings](reference/json-string-containers.md)
- [Decimal error details](reference/error-context.md)
- [`core:map`](reference/map.md)
- [Ordered maps](reference/ordered-map.md)
- [`core:set`](reference/set.md)
- [Explicit key policies](reference/key-policies.md)
- [Indexed collection changes](reference/indexed-collections.md)
- [Double-ended queues](reference/deque.md)
- [Priority queues](reference/priority-queue.md)
- [Fixed-capacity bitsets](reference/bitset.md)
- [Sorted ranges and partition points](reference/search.md)
- [Calendar dates, Unix timestamps and fixed offsets](reference/calendar.md)
- [Time](reference/time.md)
- [Time zone transitions from explicit intervals](reference/timezone.md)
- [Random numbers](reference/random.md)
- [Hashes, HMAC and HKDF over OpenSSL](reference/crypto.md), experimental, native Linux only
- [A TLS client over OpenSSL](reference/tls.md), experimental, native Linux only

### I/O and network

- [Held file metadata and timestamps](reference/file-metadata.md)
- [Strict file replacement](reference/file-replacement.md)
- [File writeback and data-only sync](reference/file-writeback.md)
- [Cooperative file locks](reference/file-lock.md)
- [Polling for directory and file changes](reference/watch.md)
- [Explicit child environments](reference/environment.md)
- [Process capture and wait budgets](reference/process.md)
- [Two-stage Linux pipelines](reference/process-pipelines.md)
- [Binary messages on a stream](reference/framing.md)
- [Write structured JSON Lines logs](reference/log.md)
- [TCP grants, connection requests and exact transfers](reference/net.md)
- [A listener for services that stay up](reference/listener.md)
- [A server for thousands of clients in one loop](reference/server.md)
- [TCP reconnects and bounded dial retries](reference/tcp-client.md)
- [UDP datagrams with one granted peer](reference/udp.md)
- [Single-use DNS lookup grants](reference/dns.md)
- [Parse HTTP requests and responses](reference/http.md)
- [Read fragmented HTTP heads](reference/http-stream.md)
- [Write fixed-length HTTP heads](reference/http-write.md)
- [Decode and encode chunked bodies](reference/http-chunked.md)
- [HTTP client and server exchanges over a reusable connection](reference/http-exchange.md)
- [Outbound TLS with explicit trust on POSIX](../tools/connected_stream/tls.md)

### Tasks

- [Batches whose size is known at run time, and scoped teams](reference/work.md)
- [Bounded channels](reference/sync.md)
- [Experimental Wasm workers](reference/wasm-workers.md)

### Tools

- [Start a Crank project](reference/project-creation.md)
- [Running a project](reference/project-entry.md)
- [Build defaults in crank.toml](reference/build-defaults.md)
- [Work with several projects](reference/workspace.md)
- [Checking item documentation](reference/checked-docs.md)
- [Explain a diagnostic](reference/diagnostic-explanations.md)
- [Replay a property check](reference/property.md)
- [Namespace import fixes](reference/auto-imports.md)
- [Extract a function](reference/extract-function.md)
- [Extract a variable](reference/extract-variable.md)
- [Missing match arms](reference/match-actions.md)
- [Generate missing trait methods](reference/trait-actions.md)

## Guides

How to use, build, test and measure Crank.

### Start

- [A tour of the language](guides/language-tour.md)
- [Install a local Crank toolchain](guides/local-install.md)
- [Run a program on each target](guides/running-programs.md)
- [Check project changes in an editor](guides/editor-projects.md)
- [Migrate a project between Crank snapshots](guides/migration.md)
- [Experimental MVP snapshot](guides/mvp-quickstart.md)

### Dependencies

- [Add a local dependency](guides/local-dependencies.md)
- [Pin a Git collection](guides/git-dependencies.md)
- [Publish a collection to a local registry](guides/local-registry.md)
- [Choosing a registry release](guides/registry-versions.md)

### Write and test

- [Collection operations and shared membership](guides/collection-operations.md)
- [Preserve adjacent responses across reads](guides/http-exchange.md)
- [Check program output against a snapshot](guides/snapshots.md)
- [Compare binary inputs across four backends](guides/fuzz-inputs.md)
- [Formatter (`crank fmt`)](guides/formatter.md)
- [What a module offers (`crank api`)](guides/module-api.md)
- [Calling Crank from C, Rust, Zig, Go and Python](guides/calling-crank.md)

### Measure and debug

- [Time a native program](guides/bench.md)
- [Benchmark measurement](guides/bench-measurement.md)
- [Compare Direct and Clang Wasm on x64 and ARM64](guides/wasm-host-comparison.md)
- [Profiling](guides/profiling.md)
- [Opt-in compiler phase profiles](guides/compiler-profile.md)
- [Measuring profile-guided builds](guides/pgo-measurement.md)
- [Native debugging with GDB](guides/native-debugging.md)
- [Wasm source debugging](guides/wasm-debugging.md)
- [Inspecting values without executing guest code](guides/debug-inspection.md)

### Build, targets and releases

- [Compiler guide](guides/compiler-guide.md)
- [Predict affected tests while running every test](guides/test-selection.md)
- [Measure native thread scaling](guides/task-scaling.md)
- [Review inferred effects against a policy](guides/effect-policy.md)
- [Offline syntax guide and agent skill](guides/offline-guide.md)
- [Suggested edits in JSON diagnostics](guides/diagnostic-fixes.md)
- [Project limits in crank.toml](guides/project-budgets.md)
- [Code generation budgets for regression tests](guides/codegen-budgets.md)
- [Native cross-link preflight](guides/native-cross.md)
- [Running a Crank byte filter on borrowed WASI streams](guides/wasi-held-streams.md)
- [Portability evidence](guides/portability.md)
- [Correctness CI](guides/ci.md)
- [Versioning and release milestones](guides/versioning.md)

## Design

Decisions and proposals. Each page starts with its status: proposal, partly built, built,
parked or superseded. `tests/test_design_status.py` checks the form.

- [Allocation domains: implementation boundary](design/allocation-domains-design.md)
- [Atomics and the memory model](design/atomics-design.md)
- [Borrowed lookup results: proposed contract](design/borrowed-results-design.md)
- [C handles: owning a pointer from a C library](design/c-handles-design.md)
- [Capability effects: enforced OS authority](design/capability-effects-design.md)
- [Cleanup: one rule for destruction, defer and drop](design/cleanup-design.md)
- [Closures](design/closures-design.md)
- [Transitive collections from local manifests](design/collection-graph-proposal.md)
- [Concurrency: structured tasks and cancellation (phase 4 design)](design/concurrency-design.md)
- [Concurrency lessons from Erlang/OTP and Go](design/concurrency-lessons.md)
- [Core depth: derive, dyn, unsafe aliasing and Wasm threads](design/core-depth-design.md)
- [CrankBase v0.1, a wide-table database workload](design/crankdb-design.md)
- [Design order, interface locks and diagnostic registry](design/design-order.md)
- [Distinct types: zero-cost nominal wrappers](design/distinct-types-design.md)
- [Cleanup values in core: proposed lookup contract](design/drop-values-in-core-design.md)
- [Enforced permissions](design/enforced-effects-design.md)
- [Enum variants with a text](design/enum-text-design.md)
- [Errors that carry data](design/error-data-design.md)
- [Final syntax: one readable form for Crank 1.0](design/final-syntax.md)
- [Proposed language and verification rules](design/full-language-spec.md)
- [Crank language release plan](design/full-language.md)
- [General-purpose Crank implementation plan](design/general-purpose.md)
- [Generics: inference, integer parameters, dyn, closures, code size](design/generics-design.md)
- [Handles, boxes and stored views](design/handles-design.md)
- [Review of three idea texts (December 2026)](design/ideas-review-2026-12.md)
- [`if` as a value](design/if-value-design.md)
- [Interop, phase 5: full C interop and library packages at zero overhead](design/interop-design.md)
- [Keyed table hash: the seed of core maps](design/keyed-hash.md)
- [Language direction: what to take, what to refuse, how to replace code step by step](design/language-direction.md)
- [Servers with thousands of connections](design/large-servers-design.md) · [Proposed shared-port trial](design/large-servers-design.md#s4-shared-port-trial)
- [Native macOS server trial](design/macos-server-decision.md)
- [Lean 4 as an out-of-band verification oracle](design/lean-oracle.md)
- [A listener: services that stay up](design/listener-design.md)
- [Memory: allocators, bounds, profiles and failure](design/memory-design.md)
- [Module interfaces: check a module against its imports, not their source](design/module-interfaces-design.md)
- [`match` on text](design/text-match-design.md)
- [Passing on a narrower error](design/narrow-errors-design.md)
- [Network capabilities, first slices](design/network-capabilities.md)
- [Numerics: integers, floats, conversions and SIMD](design/numerics-design.md)
- [Kind of an open file](design/open-file-kind.md)
- [Kernel writer locks and open-file experiments](design/open-file-locks.md)
- [Modification time of an open file](design/open-file-timestamps.md)
- [Optional references: `Option(ref T)`](design/optional-references-design.md)
- [Parts of one slice for several tasks](design/parallel-parts-design.md)
- [Several child processes at once](design/parallel-processes-design.md)
- [A private edit in 200 ms: a compiler session on the module store](design/private-edit-design.md)
- [Module compiler parity with legacy sessions](design/session-parity.md)
- [Host-provided random bytes](design/random-host-entropy.md)
- [Reference fields in the formatter and build tool](design/reference-field-applications.md)
- [References in records: `ref T` as a field](design/references-in-records-design.md)
- [Shared atomic cells](design/shared-atomics-design.md)
- [Explicit SIMD, first slice](design/simd-first-slice.md)
- [Wider SIMD for Crank](design/wider-simd.md)
- [Small integers: `i8`, `i16`, `u16`](design/small-integers-design.md)
- [Syntax ergonomics: less to write, nothing hidden](design/syntax-ergonomics.md)
- [Text formatting and printing without hidden allocation](design/text-format-design.md)
- [Threads, Wasm threads and I/O inside tasks](design/threads-and-task-io.md)
- [HTTPS and cryptography over a C library](design/tls-design.md)
- [Tooling: the `crank` command, manifest, lockfile, profiles, tests, formatter and compiler library](design/tooling-design.md)
- [Typed errors](design/typed-errors-design.md)
- [Unsafe memory model](design/unsafe-model-design.md)
- [Carrying valid text through types](design/valid-text-design.md)
- [Views inside other values](design/views-in-values-design.md)
- [Windows target: core:dir and a target in the checker](design/windows-target-design.md)

## Compiler internals

How the compiler works, for contributors.

- [Compiler data layout for performance and self-hosting](internals/compiler-data-layout.md)
- [Sharing transitive checked dependencies](internals/dependency-summary-sharing.md)
- [Direct Wasm slice descriptor fields](internals/direct-slice-promotion.md)
- [Direct Wasm immediate try-push fusion](internals/direct-try-push.md)
- [C Emission Reuse Contract](internals/emission-reuse-contract.md)
- [Emitted C body reuse](internals/emitted-c-reuse.md)
- [Restoring editor state across restarts](internals/editor-restart.md)
- [Reusable frontend parsing](internals/frontend-cache.md)
- [Immutable analysis pilot](internals/immutable-analysis-pilot.md)
- [Incremental scalar-call reuse](internals/incremental-pass-reuse.md)
- [Incremental native object builds](internals/native-incremental.md)
- [Fresh resolver observations](internals/resolver-freshness.md)
- [Self-hosted lexer slice](internals/selfhost-lexer.md)
- [Bounded self-hosted parser](internals/selfhost-parser.md)
- [Frontend corpus inventory](internals/selfhost-inventory.md)
- [Semantic dependency identities and persistent session](internals/semantic-cache-foundation.md)
- [Syntax identity and immutable function snapshot foundations](internals/semantic-identities.md)
- [Direct Wasm scalar leaves in structural equality](internals/structural-equality-lowering.md)

## Status

What is complete, what is missing and how Crank compares.

- [Production readiness checks](status/production-readiness.md)
- [What works, and its limits](status/capabilities.md)
- [Completeness: what Crank needs before self-hosting](status/completeness.md)
- [General-purpose qualification for #290](status/qualification-290.md)
- [Release exclusion review for #277](status/exclusions-277.md)
- [Safety review: what was attacked and what is left](status/safety-review.md)
- [Language gaps: what Crank lacks to be a production systems language](status/language-gaps.md)
- [Parity audit: Crank against C, Rust, Go and Zig](status/parity-audit.md)
- [Kernel suitability: what Crank needs to be a foundation for a project like Linux](status/kernel-suitability.md)

### Safety review package

- [Safety claim, threat model and attack method](review/README.md)
- [Threat model](review/threat-model.md)
- [Rules under review](review/rules.md)
- [Attack ideas](review/attack-ideas.md)
- [How to run things](review/howto.md)
- [Safety review sign-off](review/signoff-template.md)

## Benchmarks and reports

Experiments and their measurements.

- [Borrowed access and explicit copying](reports/borrowing-benchmark.md)
- [Python compiler performance and cleanup](reports/python-compiler-priorities.md)
- [Paired Direct and Clang Wasm results on x64 and ARM64](reports/wasm-hosts.md)
- [Native watch and editor save latency](reports/build-watch.md)
- [Linked saves through client exit](reports/linked-saves.md)
- [Native gzip and SQLite streaming](reports/native-streaming.md)
- [KV private edits through hosted C](reports/private-edit-c-profile.md)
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
- [Which checkout had what](history/snapshots.md)
