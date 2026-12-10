# Fixed Wasm linear-memory budgets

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

The [bounded-memory example](../examples/bounded-memory.uni) tries fill, owning
reservation and clone requests that exceed the space in a two-page instance.
Its bitmask reports which operations returned the expected allocation error,
while checks inside the program validate surviving values and cleanup.

```sh
python3 uni.py build examples/bounded-memory.uni --target wasm --wasm-backend direct --wasm-memory-pages 2 -o outputs/bounded-memory
node wasm-call.mjs outputs/bounded-memory arena_probe
node wasm-call.mjs outputs/bounded-memory live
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
[resource profiles](RESOURCE-PROFILES.md) and the
[owning-buffer contract](OWNING-BUFFER-TEST-CONTRACT.md).

## Resource profiles

`--profile hosted|bounded|freestanding` selects the profile at build time.
`bounded` is the hosted allocator under a fixed total, so it requires
`--memory-limit <bytes with units>` (for example `--memory-limit 64MiB`). On
Wasm the limit rounds up to whole 64 KiB pages and means what
`--wasm-memory-pages` means; the page option stays as an alias, and giving
both with different values is an error. A bounded build writes
`module.profile.json` naming the profile, the provider set, the bound and
the artifact hash.

No native or interpreter bound exists yet, so `--profile bounded` and
`--memory-limit` are rejected on `--target native` and `--target both`
instead of being built as hosted.

A freestanding rejection (`P001`) names the call chain from the entry point
to the offending intrinsic. Independently of the profile, every build rejects
a bundled `base:` module whose call graph reaches an intrinsic backed by the
OS, libc or the system heap. The membership table is `BASE_MODULES` in
`resource_profile.py`; the diagnostic is `E740`, the first code of the block
`E740`-`E749` reserved for base-profile enforcement.
