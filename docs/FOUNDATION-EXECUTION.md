# Foundational implementation programme

Baseline: `2f9662b`, finite nested owning storage. The user authorized all seven
phases below. A phase is complete only after implementation, independent review,
appropriate differential/sanitizer checks and integration. Design proposals are
not completed features. Benchmark archives remain historical evidence.

| Phase | Deliverable | Current state / dependency |
| --- | --- | --- |
| 1. Transfer and extraction | Total consuming record destructuring; replacement returning the previous value; indexed extraction without holes | Atomic record destructuring implemented and gated (14545bd). Indexed replacement/removal will trap on invalid indices; whether those traps retain existing non-unwinding semantics or require cleanup is still awaiting the user's answer. |
| 2. Scoped mutable access | Scoped element aliases, field reborrowing and mutable iteration with parent relocation excluded | Implemented and gated (feebf51): lexical mutable aliases, transitive reborrow suspension and mutable owning-element iteration. Whole-root exclusion remains conservative. |
| 3. Library invariants | Private fields, controlled construction, lexical module isolation | Implemented and independently verified: private fields, controlled construction and both directions of module-name isolation. Gate: 935/935 conformance, 329 units, 89 sanitizer cases, 502 Wasm entry comparisons. |
| 4. Foundational libraries | Owned validated Text and Map/Set with failure-safe growth and removal | Text implemented and gated (8ea9fa2). UTF-8-keyed Map construction, lookup, add, copyable set and rehash implemented and gated (1a7dcd4). Owning update/removal, Set and generic key protocols remain; the current map is not full generic Map completion. |
| 5. Reference application | Hashed config duplicate detection and equivalent cross-language benchmarks | Hashed parser implemented; equivalent ports and independent validation in progress. Linear sources and archives remain unchanged. No new measurements before explicit user quiet-machine clearance. |
| 6. Allocation domains | Allocator capabilities, originating deallocator, domain lifetime and reset checks | Design underway. Two instances of the same context type are distinct domains. Cleanup must retain the original domain across capability shadowing. |
| 7. Portability | Repeatable ARM64 and standalone Wasm validation | ARM64 emulation smoke passed. Wasmtime checks are now runnable. Real ARM64 hardware and ARM sanitizer validation are deferred to GitHub Actions after repository publication, as requested. |

The two Sonnet implementation workers and Opus independent reviewer share a
working tree with the coordinator. Changes are divided by owned files. One full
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
[the operational contract](OPERATIONAL-CONTRACT.md#storage-specific-arm64-smoke).
