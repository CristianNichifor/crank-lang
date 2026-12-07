# Semantic dependency identity foundation

This opt-in API records dependency identity. It does **not** implement semantic
cache reuse. Existing `compile_path`, `ParseCache`, checking, lowering and build
behavior are unchanged. No CLI option, persistent cache, cache hit, skipped pass,
or performance claim is introduced.

```python
from semantic_dependencies import capture_manifest

manifest = capture_manifest("examples/numeric.uni")
identity = manifest.key
same = manifest.revalidate()  # Resolves and checks the whole program again.
```

A successful capture returns only frozen dataclasses containing strings and
nested tuples, never an AST, checker, IR, generic environment or mutable analysis
summary. `to_dict()` returns a detached serialization. The API does not load
untrusted serialized records or create files. Failures raise the normal frontend
`Fault` or a `DependencyChanged` consistency error and return no manifest.

## Dependency boundaries observed in the current compiler

`ParseCache` in `modules.py` retains unmodified parse trees by resolved path and
source-text digest. Each use gets a deep copy. Every new `ModuleLoader` still
reads sources, resolves imports and assigns module identities, public mappings,
type operands, private names and generic template names in traversal order.

The checker mutates the resulting program and forks generic-data state. Lowering
then materializes concrete generic function/data instances, rechecks them with a
new checker, lowers matches, and runs ownership, liveness, origin analysis,
allocator provenance, last-use drop insertion, arena cleanup verification,
key-policy effect checks and IR verification. A checker signature table or
per-file public API hash is not a sufficient reusable semantic boundary.

The prerequisite subclasses `ModuleLoader` only to observe `visit` calls; the
existing loader chooses every import target, including local `core.*` shadowing
and builtin fallback. Capture invokes full checking and `lower(checker)` on
every call, including warm parse-cache calls, and discards all mutable results.

## Identity contents and assumptions

- Absolute invocation and resolved entry paths both participate. Moving a tree
  or retargeting its entry symlink changes identity. Diagnostic/source-location
  identity is deliberately not relocated.
- Sources retain first-visit traversal order, matching the module loader's
  module identity assignment. Both exact raw-byte SHA-256 and checked decoded
  text SHA-256 participate. Raw newline edits invalidate even when universal
  newline decoding produces identical text. Decoding follows the loader's
  default Python text encoding.
- Import edges retain visit order, repeated edges, absolute selected input and
  resolved target paths, importer identity and the import token's start/end,
  line and column. Spans index decoded source characters, not raw byte offsets.
  The full source hash carries selective import spelling and symbol order.
- All reachable source bytes participate, including private bodies, unused
  declarations, generic templates/constraints, privacy/export flags, contexts,
  using capabilities, allocator policy and foreign declaration metadata.
- Compiler identity conservatively includes every root Python source file,
  compiler root path, Python executable path/content, interpreter version and
  implementation/cache tag, process flags, recursion limit, text/filesystem
  encodings, architecture and byte order. This intentionally
  over-invalidates unrelated root Python changes. Newly added root Python files
  also invalidate. Imported core library source is already part of the actual
  reachable source closure.
- `compile_path` currently has no frontend semantic option overrides. Backend
  target, optimization, LTO, profile and emission options are not inputs to this
  frontend-only identity; they still require their existing later checks and
  separate artifact keys. A future option that changes checking/lowering must
  become an explicit versioned identity field before reuse is considered.
- Checked source text is compared with a fresh read before returning. Entry and
  chosen import symlink resolution and compiler identity are checked again.
  This is consistency checking for cooperative local editing, not an atomic
  filesystem snapshot or defense against adversarial concurrent file swapping.

`revalidate()` reruns actual resolution and the full semantic pipeline. Thus a
new local core shadow, deleted dependency, symlink change, cycle or privacy/type
error cannot be hidden behind a previously successful manifest. It may raise a
normal compile failure instead of reporting only an identity mismatch. File
mtime, file size and a manifest alone never authorize reuse.

## Conservative future reuse design, not implemented

The first plausible semantic cache boundary is an immutable **whole-program**
checked/lowered snapshot after all existing analyses and IR verification, keyed
by a freshly resolved, ordered closure plus compiler/session identity and every
semantic option. Do not begin with per-function reuse: generic specialization
order, private module identities, transitive effects, borrow roots and actual
cleanup checks currently cross those boundaries.

A future implementation must separate fresh resolution/dependency discovery
from mutable checking, record resolver search decisions (including absence of a
higher-priority local core shadow), and verify that the whole resolution graph
and implementation stayed stable before publishing a cache entry. The current
recording subclass and full-recheck `revalidate` are observation tools, not that
reuse algorithm.

Compiler disk hashes do not attest already imported Python code objects. A future
reusable compiler session must establish its identity before imports (or start a
fresh pinned subprocess) and reject implementation drift; simply hashing changed
files after their old code was loaded would be insufficient. Imported compiler
extensions, runtime dependencies and new configuration/environment inputs must
also enter that contract if introduced. The present prerequisite never reuses a
semantic result, so it makes no loaded-code attestation claim.

Published snapshots must be deeply immutable or privately owned. Each consumer
must receive an independent mutable copy with preserved token/path/span identity
before passes that rewrite IR or attach analysis/backend metadata. Mutation of a
returned serialization, parse result, lowered IR or failed compilation must not
change any private successful snapshot. Negative results/diagnostics should not
be cached in the first reuse slice. Exceptions and consistency failures must not
publish entries. Every lifetime/generic/privacy/capability analysis continues to
run until that separate design receives independent review and its equivalence
tests pass.

## Focused validation

```sh
PYTHONPATH=tests:. python -m unittest test_semantic_dependencies test_parse_cache
```

Tests cover deterministic ordered identities, same-size/same-mtime edits, private
and unused declarations, import order, deletions/cycles/privacy failures, local
core shadowing, equal source at different paths, symlink retargeting, raw newline
identity, frozen records/detached serialization, full ownership/origin/lowering
execution on warm capture, concrete generic failure, owner misuse, source changes
during checking and compiler identity changes. No builds or timing measurements
are required for this foundation.
