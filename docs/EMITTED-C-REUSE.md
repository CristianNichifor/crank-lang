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
