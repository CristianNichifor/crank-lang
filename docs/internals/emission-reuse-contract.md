# C Emission Reuse Contract

## First implementation slice

Start with a **whole-program hosted C emission bundle cache** owned by
`SemanticSession`. Do not cache individual functions or modules in this slice.
The cache should avoid re-running `CBackend.generate()` for an unchanged
program while leaving native/Wasm compilation and linking to the existing build
path.

The lookup key should be:

```
(DependencyManifest.key, profile, C-emission-resource digest)
```

`DependencyManifest.key` already covers the absolute entry and resolved paths,
raw and decoded source identities, import edges, failed and successful
resolution probes, compiler Python-source hashes, Python executable/version,
flags, platform, encodings, and recursion limit. It is an O(1) value after the
manifest has been built; do not fingerprint the IR to find a cache entry.

The current `SemanticSession.compile()` computes the manifest before checking
and lowering, but returns only IR. A first implementation should keep the key
inside a session-owned `emit_c(entry, profile)` path (or an equivalent private
operation that owns discovery through emission). Do not add a reusable public
`CBackend` cache parameter that accepts arbitrary caller IR or a caller-supplied
key. On a hit, revalidate the manifest and return a detached bundle. On a miss,
check/lower, generate the bundle, revalidate, then publish. Failed generation
or changed dependencies must publish nothing.

The initial bundle should cover the complete output of one fresh emitter:

- `source` and export/test manifest returned by `generate()`;
- `native_header`, `native_modules` and `native_entry`, which native object
  construction consumes;
- layout manifest, foreign header and provider ABI header when present;
- serialized IR dump if the cache is intended to skip that serialization too.

Store immutable strings/serialized values, not a live `CBackend` instance. The
backend accumulates `types` and `helpers`, assigns type names from discovery
order, resets a temporary counter per function, maps function symbols from
whole-IR order/exports/tests, and groups native bodies by `fn.token.file`.
These are whole-program emission effects. A whole bundle key handles them
without inventing a function fingerprint or splitting helpers from their
consumers.

## Inputs the key must cover

| Input | Available today? | Treatment |
| --- | --- | --- |
| Entry source and every loaded module's exact text/bytes | Yes, in the dependency manifest | Covered by `DependencyManifest.key` |
| Import order, resolved paths, search probes, module source paths | Yes | Covered by the manifest; required for mangling and native module grouping |
| Compiler Python sources and runtime identity | Yes | Covered by `CompilerIdentity` |
| Generic specialization results, records, exports, tests, function order | Not as a cheap standalone IR identity | Derive from the full source/compiler manifest; do not claim module-local reuse |
| C runtime/resource headers | No | Add their content digests to the emission-resource digest |
| Backend profile | Known at emission time | Include it; `freestanding` runs `prepare_freestanding()` and changes IR/output |
| Target, optimization, LTO, memory budget and artifact kind | Known only in build options | These affect compilation/linking, not `CBackend.generate()`; keep them in the downstream build/object cache key |
| Arbitrary `ProgramIR` or `Checker` mutation after construction | No trusted identity | Disable emission reuse for ordinary `CBackend(checker_or_ir)` calls without a session-owned key |

The resource digest must include at least the files read by `generate()`:
`runtime/c/c_runtime.h`, `runtime/c/c_arena_runtime.h`, `runtime/c/uni_allocator_provider.h`,
`runtime/c/c_provider_runtime.h`, `runtime/c/c_provider_domains.h`, and, for a program that
prints a float, `runtime/c/c_pow5_tables.h` and `runtime/c/c_float_ryu.h`. Hashing all seven
unconditionally is simple and safe. The current semantic compiler identity
hashes root `*.py` files and does not cover these headers.

`CBackend.__init__()` creates layouts/destruction caches over the records;
`BackendLayouts` explicitly assumes records do not change after construction.
For freestanding profile, construction also calls `prepare_freestanding()` and
changes the IR before generation. `generate()` adds helper requirements while
traversing functions and discovers C types through `ctype()`. The cache
therefore owns the whole generated bundle, including those derived products.
Do not reuse a live emitter or assume that a single function's code is
independent of the order in which earlier functions registered helpers or C
type names.

## Why not cache by module syntax hash

The same module text can produce different C when its import resolution changes,
when another module changes a generic instance, or when whole-program
declarations change exports, `main`, tests, symbol numbering, layout records,
or reachability. Imported names are rewritten to module-qualified identities;
generic call sites drive specialization names and insertion order. C signatures
refer to the global function-symbol map, helper definitions are collected across
functions, type names are assigned by global traversal, and `native_modules`
groups emitted bodies by source path. A syntax hash for one module proves none
of those dependencies. The first slice is deliberately whole-program.

## Regression matrix

Add executable tests before enabling the cache. Compare all bundle fields
byte-for-byte against uncached generation and instrument generation count so a
hit proves it skipped `CBackend.generate()`.

| Case | Expected result |
| --- | --- |
| Same entry, sources, import probes, compiler identity and profile | Hit; detached bundle equals uncached output |
| Edit a function body while retaining its signature | Miss |
| Change an imported file or import resolution target | Miss |
| A previously missing higher-precedence import candidate appears | Miss from resolution-probe change |
| Reorder declarations or change export/test/main membership | Miss |
| Change a generic call's type/constant argument or generic constraint | Miss |
| Change a runtime/helper header digest | Miss |
| Hosted versus freestanding profile | Separate entries; freestanding IR preparation is never reused as hosted output |
| Foreign/provider/unsafe feature or provider header change | Miss; all conditional headers and module outputs match uncached generation |
| Change target, optimization, LTO, memory pages, or executable/shared artifact selection | Emission bundle may hit; downstream build/object cache must miss when its own inputs differ |
| Raw checker/IR passed directly to the ordinary backend | Cache bypass; existing behavior remains |
| Generation failure or post-generation manifest drift | No cache publication |
| Eviction and subsequent regeneration | Same output as a cold emission; no stale module/helper/header fields |

Run the focused tests with the repository's unittest runner, then the backend,
semantic-session and build integration suites. In particular retain full IR/C
bundle parity tests and add tests that exercise two source modules, a generic
specialization, a helper-emitting arithmetic operation, records/layouts, and
both profiles. No benchmark or profiling result is a correctness gate.

## Prerequisites and current status

- The semantic-session dependency manifest and bounded IR snapshot cache exist.
- The session miss now uses a loader-owned, one-shot check-and-lower operation;
  the ordinary `lower(checker)` path still deep-copies and remains the default.
- `CBackend.generate()` has no emitted-code cache, and the session does not
  currently publish a semantic key alongside returned IR.
- The compiler identity does not include C runtime headers, so their digests
  must be added before any C emission cache is sound.
- `freestanding` emission mutates its IR in `prepare_freestanding()`; cache
  lookup and bundle generation must use a fresh session result and a distinct
  profile key.
- The source-manifest key is sufficient for whole-program reuse under the
  strict session runtime. It is unavailable for arbitrary caller-mutated IR,
  which must keep the uncached path.

The current lowerer prototype is safe for the session miss boundary: the
recording loader keeps its discovered program private, checks it internally,
and returns IR only; the session revalidates before publishing its deep-copied
snapshot. The prototype excludes the function whose token aliases the program
root token, preserving the clone-path graph shape. It leaves generic
specializations copied, snapshots call signatures before moving eligible
functions, and builds fresh IR analyses afterward. This is not authorization
for callers to consume arbitrary checkers through the private lowering hook.
