# Emitted C body reuse

`CEmissionSession` is an opt-in producer API for reusing emitted C function
bodies across successful edits. It compiles and emits before returning the
mutable compatibility IR, so callers cannot mutate that IR before the current
emission consults the cache.

Save this as `emit_client.py` next to `main.uni`, then invoke it through the
compiler's strict bootstrap so the repository is placed on the isolated
interpreter's import path:

```sh
python3 -I -S semantic_session.py emit_client.py
```

```python
from emitted_c import CEmissionSession

session = CEmissionSession()
try:
    result = session.compile("main.uni")
    print(result.source)
    print(f"reused {result.body_hits} C bodies")
finally:
    session.close()
```

For repeated hosted native builds in one strict-bootstrap client, use the
session build path. It keeps the C backend private through linking and returns
only published artifact paths, the manifest, and reuse counters:

```python
from emitted_c import CEmissionSession

session = CEmissionSession()
try:
    result = session.build("main.uni", "out", native_artifact="exe")
    print(result.artifacts)
    print(f"reused {result.body_hits} C bodies and {result.native_objects_reused} native objects")
finally:
    session.close()
```

The cache uses immutable snapshots from `FunctionReuseSession` as its function
identity and retains only generated body text plus that body's full helper
requirements. The complete ordered C function-symbol mapping and backend mode
are checked once per emission. Snapshot misses, unsupported backend modes and
functions outside the scalar eligibility set use ordinary C emission. The
cache publishes only after the whole C bundle is generated successfully and
retains only the latest successful bundle.

Supported functions have scalar signatures and bodies; scalar callers may call
the validated generic scalar leaf specializations supported by
`FunctionReuseSession`. Aggregate, context, region, arena/provider and foreign
paths are emitted fresh. Function signatures, runtime headers, helper source,
native modules, native entry wrappers and manifests are assembled on every
request. The existing native object hash cache is separate.

This API does not change default CLI/build behavior and makes no speedup claim.
Session native builds require `native_artifact="exe"`, `"shared"`, or
`"both"`, use the hosted profile, and reject foreign/provider features. They
stage generated files and native-cache entries, then check the exact loaded
source inputs and strict compiler identity before publishing C-body cache
entries, native-cache entries, and build artifacts. A successful semantic
compile may remain cached if later C emission or linking fails; those failures
do not commit staged C-body entries, native-cache entries, or artifacts.
Compilation, link, and freshness failures leave the published build untouched.
Publishing several files uses filesystem renames and is not crash-atomic if a
rename itself fails partway through publication.
