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
| 4. Foundational libraries | Owned validated Text and Map/Set with failure-safe growth and removal | Text implemented and gated (8ea9fa2). UTF-8-keyed Map construction, lookup, add, copyable set and rehash implemented and gated (1a7dcd4). Insert-only UTF-8 Set implemented and gated (3dc3062). Owning update/removal and Set removal are implemented and gated (1,067/1,067 checks). Generic key protocols remain; the current map is not full generic Map completion. |
| 5. Reference application | Hashed config duplicate detection and equivalent cross-language benchmarks | Hashed parser and equivalent ports implemented and gated. Five-round measurements at d2ef56e passed 1,585 preflight comparisons and independent audit; archived in benchmarks/config-hashed/results/d2ef56e. Linear sources and archives remain unchanged. Comparisons include library and allocation differences, not compiler effects alone. |
| 6. Allocation domains | Allocator capabilities, originating deallocator, domain lifetime and reset checks | Hosted flat arenas implemented and gated (1,084/1,084 checks): provenance, actual-cleanup reset checks, original-domain growth, zero-capacity identity and live-block routing. See [the API](ARENAS.md). Nested ownership and arena-backed libraries remain staged work; fixed-region and general allocator capabilities remain unimplemented. |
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
[the operational contract](OPERATIONAL-CONTRACT.md#storage-specific-arm64-smoke).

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
Earlier reports remain unchanged. See [Portability evidence](PORTABILITY.md)
for the corpus, reproduction command and exclusions.

Current integration: indexed replacement/removal, owning Map update/removal and
Set removal are implemented and gated: 1,067/1,067 conformance checks,
106 native sanitizer fixtures and 554 Direct/Clang entry comparisons across
141 supported fixtures, with none unsupported. Remaining work: implement
nested ownership/domain effects and arena-backed collections; validate on real
ARM64 hardware after publication. Hosted flat arenas now pass a separate full
gate of 1,084 checks. No new timing run was part of this checkpoint.
