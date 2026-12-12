# Fixed Wasm linear-memory budgets

> **Design decisions superseded** by [docs/design/memory-design.md](../design/memory-design.md) (2026-12-10), the design authority for allocators, memory bounds, profiles and the failure model. This file remains the reference for implemented behaviour.

`--wasm-memory-pages N` gives a compiled Wasm instance one fixed linear memory:
its initial size and maximum size are both `N` pages of 65,536 bytes. The option
accepts integers from 2 through 65,536 and requires `--target wasm`. Both build
APIs accept the corresponding optional keyword `wasm_memory_pages=N`.

This works with hosted and freestanding Wasm builds. Omitting the option preserves
the existing default. A scalar-only program also receives the requested memory
when the option is explicit. This is a fixed budget for linear memory, not a
replacement allocator API or a total process-memory limit.

## Allocation and lifetime

The existing instance allocator uses the space remaining after static data,
reserved stack storage, alignment and allocation headers. It may reuse freed
blocks. It cannot grow the fixed memory or fall back to another heap. A request
that cannot fit returns the existing `allocation failed` error. Cleanup, moves,
cloning and initialized-prefix ownership retain their existing semantics. Normal
language errors unwind; runtime traps retain the existing teardown behavior and
do not acquire an owner-cleanup guarantee from this option.

The 64 MiB per-request payload limit still applies independently. Fragmentation
and simultaneous live allocations can make a smaller request fail. The same page
budget need not yield identical usable heap bytes across the two backends because
their static data, stack layout and allocator overhead can differ.

The compiler rejects a budget that cannot fit its static data and reserved stack.
This does not prove that arbitrary recursion or runtime stack use will fit.
A large declared memory may fail host instantiation before a program starts;
that host failure is distinct from an in-program allocation error. Wasm engine
code, JIT metadata, host adapters and host copies of input are outside this bound.

## Artifact evidence

A budgeted build verifies that the emitted binary declares exactly one unshared
memory32 with the requested initial and maximum page counts. Imported memory is
rejected; hosted function imports remain permitted. `module.memory.json` records
`format`, `initial_pages`, `max_pages`, `initial_bytes`, `max_bytes` and the Wasm
`sha256`. A freestanding budgeted build also retains `module.profile.json`.

The build stages candidate artifacts before publication. A rejected candidate
must not replace a previous successful binary, manifest or evidence file. An
unbudgeted Wasm rebuild removes obsolete memory-budget evidence after success.
Always use the recorded hash to identify the binary covered by the evidence.

## Compile and exercise exhaustion

The [bounded-memory example](../../examples/bounded-memory.crk) tries fill, owning
reservation and clone requests that exceed the space in a two-page instance.
Its bitmask reports which operations returned the expected allocation error,
while checks inside the program validate surviving values and cleanup.

```sh
./crank build examples/bounded-memory.crk --target wasm --wasm-backend direct --wasm-memory-pages 2 -o outputs/bounded-memory
node runtime/js/wasm-call.mjs outputs/bounded-memory arena_probe
node runtime/js/wasm-call.mjs outputs/bounded-memory live
```

The expected results are `7` and `0`. Replace `--wasm-backend direct` with
`--wasm-backend clang --release` to check the reference backend. Without the fixed
budget the requests can succeed, so the probe reports `0`. This is a systems-layer
example: it deliberately allocates and therefore cannot use the freestanding
profile. Each shell invocation creates a new instance; the independent tests also
exercise repeated calls on a single instance.

## Roadmap boundary

This delivers a single fixed instance domain with implicit provenance. It does
not let source code choose between allocators or reset an arena while owners are
live. Lexical allocator substitution needs a domain identity and a lifetime rule
that survives returned owners, nested aggregates and deferred destruction. See
[resource profiles](resource-profiles.md) and the
[owning-buffer contract](owning-buffer-test-contract.md).

## The bounded profile

`crank build --profile bounded --memory-limit 64MiB` names this configuration
as a profile on every target. It emits the same code as a hosted build with
the same `--memory-limit` and adds `module.profile.json`, which records the
bound, what it covers per target (the native bound is heap-only, the Wasm
bound sits inside fixed linear memory), the provider set and the artifact
hashes. Without `--memory-limit` it is rejected with E810 rather than built as
hosted. See "Resource profiles" in [SPEC.md](../../SPEC.md).
