# Reusable frontend parsing

Long-lived compiler clients can explicitly share a bounded parsing session:

```python
from crank_lang.frontend.modules import ParseCache, compile_path

cache = ParseCache(max_entries=128)
program, checker, diagnostics, sources = compile_path(path, parse_cache=cache)
# A later call rereads sources and reuses only unchanged parsed modules.
program, checker, diagnostics, sources = compile_path(path, parse_cache=cache)
```

The cache is optional and process-local. Ordinary CLI builds remain unchanged.
Each entry is keyed by resolved module path and SHA-256 of the source text read
by the loader, rather than timestamps. Failed parses are not cached. A changed
path replaces its old entry; least-recently-used entries are evicted at the
configured bound. `hits` and `misses` count parse lookups, not semantic reuse.
The entry bound is not a byte-memory limit.
Trees exceeding the snapshot copier's recursion limit fall back to fresh
parsing; opting into the cache must not reduce the accepted source nesting limit.

Cached ASTs are private snapshots. Every hit returns an independent copy before
module renaming, privacy checks, specialization, ownership checks or lowering can
mutate it. Source paths and token locations belong to that module. Import cycles,
deleted files, export changes and changed dependencies are checked again even
when the importing source was unchanged.

This is the parsing prerequisite for incremental frontend compilation, not a
semantic dependency cache. Resolution and checking still run on the complete
reachable program, and no diagnostic or checked IR is reused. Persistent caches,
cross-process compiler-version invalidation, semantic dependency fingerprints,
parallel access to a shared session and measured compile-time improvements are
not established by this slice. Use a separate session per concurrent client.

Regression coverage compares cold and warm lowered IR, changes an imported file
while preserving size and timestamps, changes exports/import order, introduces
cycles and missing files, checks source-specific diagnostics, and mutates a
returned AST before another cache hit.
