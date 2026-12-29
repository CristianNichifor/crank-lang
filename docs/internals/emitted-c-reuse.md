# Emitted C body reuse

`CEmissionSession` is an opt-in producer API for reusing emitted C function
bodies across successful edits. It compiles and emits before returning the
mutable compatibility IR, so callers cannot mutate that IR before the current
emission consults the cache.

Save this as `emit_client.py` next to `main.crk`, then invoke it through the
compiler's strict bootstrap so the repository is placed on the isolated
interpreter's import path:

```sh
python3 -I -S crank_lang/incremental/compiler_bootstrap.py emit_client.py
```

```python
from crank_lang.backends.c.emitted_c import CEmissionSession

session = CEmissionSession()
try:
    result = session.compile("main.crk")
    print(result.source)
    print(f"reused {result.body_hits} C bodies")
finally:
    session.close()
```

Use `session.emit("main.crk")` when you only need the C bundle. It returns
the same `source`, `manifest`, `native_header`, `native_modules`, `native_entry`,
`body_hits` and `eligible_bodies_emitted` fields as `compile()`, with no `ir` or
`compilation` field. Both methods finish checking the program and assembling
the C bundle before returning.

`emit()` also keeps its last bundle with the dependency manifest that produced
it. A later `emit()` for the same entry path and profile reads every recorded
source, repeats every recorded import search and hashes the runtime headers the
C backend reads. When all of them match, it checks the compiler identity, with
the session's strict or stat-guarded interpreter digest, and returns a copy of
that bundle with `bundle_reused` set, without parsing or checking. Any
difference, including a comment, a new file that shadows a builtin module or an
unreadable source, runs the ordinary request. `compile()`, `build()` and a
successful `emit()` of other inputs replace the retained bundle; a failed
request keeps it. Pass `CEmissionSession(reuse_unchanged_bundle=False)` to
measure per-function reuse on unchanged sources. `tools/bench/benchmark_edit_reuse.py`
measures both arms on the aggregate workload in `benchmarks/edit-reuse/workload`.

For repeated hosted native builds in one strict-bootstrap client, use the
session build path. It keeps the C backend private through linking and returns
only published artifact paths, the manifest, and reuse counters:

```python
from crank_lang.backends.c.emitted_c import CEmissionSession

session = CEmissionSession()
try:
    result = session.build("main.crk", "out", native_artifact="exe")
    print(result.artifacts)
    print(f"reused {result.body_hits} C bodies and {result.native_objects_reused} native objects")
finally:
    session.close()
```

The producer gives each eligible function a checked generation. An unchanged
source key, successful body replay without a name remap, and equal checked
dependencies allow it to share the previous generation. C fragments are keyed
by that generation and the C signature. The emitter also checks the complete
ordered C symbol mapping and backend mode. Unsupported functions and modes
use ordinary C emission.

The producer keeps a compact, process-local image of the lowered replay body.
`compile()` also captures the final checked function with its binding and
summary context. The images describe different compiler phases. `emit()` and
`build()` do not capture new final images because they do not return IR or
snapshots. They still retain the lowered replay image and reuse C bodies. A
later `compile()` can reuse the C body and capture a missing final image from
its verified IR. An intervening `emit()` or `build()` keeps any existing image
for a generation that remains valid. Timings for `emit()` and `compile()` cover
different return contracts and should be labeled separately.

Reading `result.ir` or the generated artifacts leaves the images compact.
Reading `result.compilation.snapshots` or calling
`result.compilation.snapshot(name)` materializes the ordinary
immutable snapshots from isolated final images. Shared generations return the
same snapshot object, including after a caller mutates its own IR. Direct
`FunctionReuseSession.compile()` callers still receive eagerly built snapshots.
On the `compile()` emission path, `snapshots_built` counts newly captured final
images, not materialized `FunctionSnapshot` objects. `snapshot_hits` counts
reused images or already materialized snapshots. Inspecting snapshots can add
work and memory after compilation; timing reports must state whether they
inspect them.

Supported functions have scalar signatures and bodies; scalar callers may call
the validated generic scalar leaf specializations supported by
`FunctionReuseSession`. Aggregate, context, region, arena/provider and foreign
paths are emitted fresh. Function signatures, runtime headers, helper source,
native modules, native entry wrappers and manifests are assembled on every
request. The existing native object hash cache is separate.

The Lowerer verifies the complete IR, including replayed bodies, on every
request. Session staging then only reads that IR and keeps it private through
C backend construction, so it avoids repeating the same verification there.
Passing IR to `CBackend()` directly still verifies it, including an IR returned
by an earlier `compile()` request.

After profile filtering, the private session backend skips separate allocator
authority and fixed-region scans if the broad arena scan and native-provider
check find neither feature. The public `CBackend()` still runs both scans.

This API does not change default CLI/build behavior and makes no speedup claim.
`compile()` and `emit()` check source and compiler freshness through checked
staging. A successful request does not recheck after generating C. If C
generation fails, compiler drift closes the session and clears both caches.
Session native builds require `native_artifact="exe"`, `"shared"`, or
`"both"`, use the hosted profile, and reject foreign/provider features. They
stage generated files and native-cache entries, then check the exact loaded
source inputs and strict compiler identity before publishing C-body cache
entries, native-cache entries, and build artifacts. A successful request
replaces the previous semantic generations and C-body entries together. Emission
or linking failures preserve the previous successful cache.
Compilation, link, and freshness failures leave the published build untouched.
Publishing several files uses filesystem renames and is not crash-atomic if a
rename itself fails partway through publication.

## Reusing additional C fragments

Inside a session, a body outside the scalar generation cache can also reuse
its C text. The emitter checks the program environment, lowered function
content, signature and recorded function dependencies. A hit restores the
types and runtime selections used by that fragment. This step happens
after checking and lowering. A hit says nothing about whether checking was
skipped. Debug line output, trap reports, providers and foreign functions
disable this path.

The existing body counters describe the scalar cache. The compiler profiler
records additional fragment reuse separately in `session_fragment_hits` and
`session_fragment_misses`. A whole-bundle hit bypasses both caches.
