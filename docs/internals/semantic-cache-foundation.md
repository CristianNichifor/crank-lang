# Semantic dependency identities and persistent session

The `semantic_dependencies` API records dependency identity and always reruns
semantic checking. The separate opt-in `semantic_session` API below reuses complete
successful semantic results within a strictly bootstrapped persistent interpreter.
Existing `compile_path`, `ParseCache` and ordinary CLI/build behavior are unchanged.
Neither API introduces a performance claim.

```python
from crank_lang.incremental.semantic_dependencies import capture_manifest

manifest = capture_manifest("examples/numeric.crk")
identity = manifest.key
same = manifest.revalidate()  # Resolves and checks the whole program again.
```

A successful capture returns only frozen dataclasses containing strings and
nested tuples, never an AST, checker, IR, generic environment or mutable analysis
summary. `to_dict()` returns a detached serialization. The API does not load
untrusted serialized records or create files. Failures raise the normal frontend
`Fault` or a `DependencyChanged` consistency error and return no manifest.

## Dependency boundaries observed in the current compiler

`ParseCache` in `crank_lang/frontend/modules.py` retains unmodified parse trees by resolved path and
source-text digest. Each use gets a deep copy. Every new `ModuleLoader` still
reads sources, resolves imports and assigns module identities, public mappings,
type operands, private names and generic template names in traversal order.

The checker mutates the resulting program and forks generic-data state. Lowering
then materializes concrete generic function/data instances, rechecks them with a
new checker, lowers matches, and runs ownership, liveness, origin analysis,
allocator provenance, last-use drop insertion, arena cleanup verification,
key-policy effect checks and IR verification. A checker signature table or
per-file public API hash is not a sufficient reusable semantic boundary.

The prerequisite subclasses `ModuleLoader` to observe `visit` and
`resolve_import` calls. The default resolution method delegates to the existing
resolver, which chooses every import target, including local `core.*` shadowing
and builtin fallback. Its observation callback records the local `is_file()`
predicate actually evaluated for each import. Capture invokes full checking and `lower(checker)` on
every call, including warm parse-cache calls, and discards all mutable results.

## Identity contents and assumptions

- The serialized manifest format is `unified.semantic-dependencies.v2`; this is
  an observation schema version, not a compiler or product version.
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
- Frozen resolution probes retain evaluation order, repeated probes, absolute
  local candidate paths and the observed `is_file()` result. False predicates
  include absent files, directories and dangling symlinks. The probe path is
  the search candidate before symlink resolution, so a newly usable local core
  shadow changes the identity even when the previous builtin source is unchanged.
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
- The Python executable is hashed in full the first time an interpreter checks
  it. Later checks reuse that digest only while the resolved path, `st_dev`,
  `st_ino`, `st_size`, `st_mtime_ns` and `st_ctime_ns` all match the values
  observed when it was hashed. Any difference, or a failed `stat`, forces a full
  rehash, and a failed `stat` also discards the stored digest. A digest is
  stored only if the metadata stayed the same while the file was read and both
  timestamps were at least two seconds old when hashing started, so a same-size
  rewrite within one timestamp tick cannot reuse it. Root Python sources are
  still read and hashed on every check.
- Strict mode hashes the executable in full on every check and neither reads
  nor stores the reusable digest. Enable it per session with
  `CEmissionSession(verify_executable_hash=True)` (also accepted by
  `FunctionReuseSession`, `SemanticSession` and `capture_manifest`), or for
  a whole process with `UNI_STRICT_REHASH=1`. Use it for certification and
  release verification and in compiler drift tests; the metadata reuse above is
  the default for interactive and benchmark sessions.
- A persistent session checks compiler identity at each request's entry and
  again before it publishes. Where a dependency manifest is followed directly
  by a full runtime validation, only the validation checks compiler identity;
  nothing runs between them that could change it. Artifact-only emission
  checks twice per request and `CEmissionSession.compile` three times.
- `compile_path` currently has no frontend semantic option overrides. Backend
  target, optimization, LTO, profile and emission options are not inputs to this
  frontend-only identity; they still require their existing later checks and
  separate artifact keys. A future option that changes checking/lowering must
  become an explicit versioned identity field before reuse is considered.
- Local import-search predicates are checked again after lowering. Checked source
  text is compared with a fresh read before returning. Entry and
  chosen import symlink resolution and compiler identity are checked again.
  This is consistency checking for cooperative local editing, not an atomic
  filesystem snapshot or defense against adversarial concurrent file swapping.

Previously, creating a local core shadow during lowering could return a manifest
for the old builtin choice because only the selected target was rechecked.
Recording and rechecking the actual search predicate closes this observation
consistency gap. There is still no semantic cache or semantic cache hit.

`revalidate()` reruns actual resolution and the full semantic pipeline. Thus a
new local core shadow, deleted dependency, symlink change, cycle or privacy/type
error cannot be hidden behind a previously successful manifest. It may raise a
normal compile failure instead of reporting only an identity mismatch. File
mtime, file size and a manifest alone never authorize reuse.

## Opt-in persistent semantic session

`crank_lang/incremental/semantic_session.py` adds actual process-local whole-program semantic reuse.
The manifest API above still always checks and lowers; ordinary `compile_path`,
CLI commands, builds and backend behavior retain their existing APIs.

The supported entry is a strict source bootstrap, before client code or compiler
imports. For example, save this client as `/tmp/semantic-client.py`:

```python
import sys
from crank_lang.incremental.semantic_session import SemanticSession

session = SemanticSession(max_entries=4)
for _ in range(2):
    ir = session.compile(sys.argv[1])
    print(list(ir.functions), session.hits, session.misses)
session.clear()  # Discard snapshots, retain the pinned compiler identity.
session.close()
```

Run from the compiler root:

```sh
python -I -S crank_lang/incremental/compiler_bootstrap.py /tmp/semantic-client.py examples/numeric.crk
```

This runs the client in the same interpreter as the compiler and session. The
first successful request runs full checking and lowering; an unchanged second
request reuses their complete result. By default an unchanged request skips
discovery too: the session re-hashes every recorded Crank source and re-runs each
distinct resolution probe and import path check once per observation. Any
difference triggers fresh discovery.
Pass `reuse_verified_discovery=False` to discover on every request. Session counters count successful hits and
misses only. No timing or CLI speedup is implied: discovery, copying, hashing and
backend emission still cost work. This helps repeated unchanged requests in a
persistent client; separate CLI invocations share nothing.

The bootstrap uses standard-library code only until it has pinned all root Python
sources. It refuses already imported compiler modules, then imports compiler code
through a private source-only loader that compiles those captured bytes directly.
Lazy specialization/lifetime imports use the same loader; timestamp-valid stale
bytecode cannot supply compiler code. Executing the source bootstrap directly with
`-I -S` is the explicit trust root; its own later source pin does not attest the
bootstrap code already executing. Ordinary imported construction is rejected.
Around each `compile` operation, disk/interpreter identity, the source loader and
loaded compiler module identities must still match. Each identity check still lists
and reads all Python compiler sources. A file matching its pinned bytes exactly
reuses the digest computed at bootstrap, regardless of filesystem timestamps.
The `size`, `clear` and `close` operations do not perform identity checks.
Drift clears the cache and permanently
invalidates the session; clearing or restoring files cannot repin it. Restart the
interpreter to change compiler implementation. The loader remains installed for
that interpreter's lifetime.

This is a trusted, single-threaded client API: one runtime and one session per
interpreter, no compiler monkeypatching, module-global mutation, hostile client
code, or adversarial concurrent file swapping. Standard-library/native runtime
installation integrity is part of the trusted process environment. These checks
are cooperative edit detection, not a sandbox or an atomic filesystem snapshot.

`ModuleLoader.discover` performs the actual fresh import traversal, module identity
assignment and tree rewriting without `Checker.check`; `check` performs ordinary
checking, and `load` delegates to both while retaining its original return tuple.
The session discovers on every request and validates the ordered full dependency
manifest before lookup. Consequently higher-priority absent import candidates,
private/unused bodies, generic constraints/instances, effects and ownership/origin
contributors remain dependencies. A hit skips checking and lowering only when the
whole manifest matches a previously successful entry. Observations are checked
again after copying or lowering, before returning or publishing anything.

The private cache retains the complete post-`lower()` `ProgramIR`, after concrete
generic checking, ownership, liveness, origin fixed points, allocator provenance,
drop insertion, cleanup/effect checks and IR verification. It never caches a
checker or generic environment. On a miss, the fresh lowered IR belongs to the
caller and one deep copy becomes the private snapshot. On a hit, the caller
receives a deep copy of that snapshot. These independent graphs preserve internal
aliases, diagnostic tokens and paths, binding metadata, source inputs, contexts,
source native-only evidence and analysis annotations. Mutable nodes, tokens and
containers are copied; the compiler's immutable `Ty` and `Affine` records may share
identity, as may ordinary immutable Python values. This relies on their existing
immutability contract and does not freeze generic or checker state.
`ProgramIR.dump()` is not used as a serialization boundary. Returned mutable graphs
cannot mutate the private snapshot. Failures or copying/consistency exceptions
publish no entry and do not cache diagnostics. LRU retention is bounded by the
positive `max_entries` count; this is not a byte-memory limit.
The previous successful snapshot remains retained until a miss has completed its
copy and consistency checks and publishes a replacement. A failed miss preserves
that entry and the successful-request counters.

Successful edits now supersede the previous snapshot for the same absolute
invocation path, instead of retaining multiple historical revisions of that
entry until LRU eviction. Retargeting an entry symlink therefore replaces that
entry's previous revision; distinct invocation paths remain separate LRU entries.
Publication stages the replacement maps before changing the session state. The
entry bound still is not a byte limit: compilation temporarily needs the old
snapshot, the new result, and its private snapshot, and callers can retain returned
IR independently.

On a miss, the private recording loader checks and consumes its own freshly
discovered program through a one-shot method. Eligible nongeneric functions use
their existing nodes as lowering work items, avoiding their function-root deep
copy. Immutable signature records preserve forward and recursive call lookup
while bodies change. This path still runs every checking, ownership, provenance,
cleanup and IR-validation pass. Scalar signatures do not imply owner-free bodies.
Generic definitions, tests and global declarations retain their copy paths;
native-only source and functions sharing the program-root token conservatively
fall back to copying. Ordinary `lower(checker)` remains reusable and independent
of its input. A consumed checker cannot be lowered again, including after failure.
This is private ownership transfer inside the trusted session producer, not a
public API for sharing or mutating arbitrary caller-supplied graphs.

These changes establish fewer function copies and bounded revision retention,
not a measured CPU-time or peak-RSS improvement. Whole-application regressions
compare complete IR graphs, native C bundles and Direct Wasm bytes against fresh
clone-based lowering.

Existing `compiler_profile.phase` scopes expose these session stages when a
recorder is explicitly installed: `semantic session runtime identity`,
`semantic session discovery`, `semantic session dependency manifest`,
`semantic session dependency key`, `semantic session miss checking/lowering`,
`semantic session snapshot copy`, `semantic session hit return copy`, and
`semantic session publication`. Manifest scopes cover both validation points;
publication includes cache ordering, counters and eviction. Existing checking and
lowering scopes remain nested, so their exclusive time must not be added again
to the enclosing stage. Without a recorder, the scopes read no clocks and
produce no output. No environment activation or ordinary CLI behavior changes.
These scopes provide attribution hooks; removing the redundant second miss copy
does not itself establish a measured performance or peak-memory improvement.

There is no disk deserialization, per-module/function result reuse, backend cache,
or target/profile override. Returned IR remains target-independent: existing
backend target, profile, foreign-feature, memory and IR validations remain
mandatory. Native-only source evidence survives even when generic declarations
are erased. The session itself neither emits artifacts nor certifies them for a
target. Future semantic options, extensions or configuration inputs must extend
the identity contract before reuse can support them.

## Focused validation

```sh
PYTHONPATH=tests:. python -m unittest test_semantic_dependencies test_parse_cache test_semantic_session
```

Tests cover deterministic ordered identities, same-size/same-mtime edits, private
and unused declarations, import order, deletions/cycles/privacy failures, local
core shadowing, equal source at different paths, symlink retargeting, raw newline
identity, frozen records/detached serialization, full ownership/origin/lowering
execution on warm capture, concrete generic failure, owner misuse, source changes
during checking and compiler identity changes. No builds or timing measurements
are required for this foundation.

Resolution regressions also cover a core shadow appearing during lowering,
selected local files disappearing or becoming directories, dangling links becoming
files, ordered importer-relative probe paths, detached serialization, unchanged
non-core resolution, and failure before manifest publication.

Isolated session tests cover semantic-pass skipping on hits, full cold analysis,
private same-mtime edits, generic/ownership/origin/privacy failures after a hit,
source mutation during copying, complete graph isolation and aliases, bounded
LRU retention, clear/close, target restriction evidence, strict startup refusal,
stale lazy-import bytecode and permanent compiler-drift invalidation.

## Reading a versioned session

Within one strict bootstrap interpreter, `SemanticSession.read()` accepts the
same compilation inputs as `compile()` and returns a key, generation and
caller-owned IR in `result`. Each request reads one published state. Publication
replaces that state in one assignment. A change to the set of answers, clear,
or close advances the generation. Counter updates can keep the same generation.

Compare a read's generation with `session.generation` only within the same
session. A missing generation means the answer could not be published because
the session changed during the request. The session remains single-threaded.
