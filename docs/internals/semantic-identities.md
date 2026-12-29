# Syntax identity and immutable function snapshot foundations

These opt-in foundations describe freshly parsed declarations and capture
already checked function IR. They do not independently authorize semantic-pass skipping or persistent
caching. The experimental producer described below uses a deliberately narrow
reuse policy while rerunning source checking and global analyses.

## Parsed declaration identities

`ParseCache(collect_identities=True)` collects a frozen `ModuleIdentity` once on
a parse miss, before loader renaming or checker mutation. Its
`parse_with_identity(path, source)` method returns an independently mutable AST
and the immutable identity sidecar. Warm hits copy only the AST and reuse the
same identity object. Ordinary `parse()` keeps its AST-only return shape.
`ModuleLoader.module_identities` exposes sidecars by resolved module path.
Collection is disabled by default; ordinary uncached compilation does not build
identities. Opted-in cold parsing passes the parser's existing lossless token
stream to the identity builder; it does not lex the source a second time.

A declaration ID uses resolved source-module path, namespace, declaration kind,
and original source name. It excludes traversal-dependent module numbers,
declaration positions and unrelated declaration order. Duplicate names remain
represented with occurrence and ambiguity metadata; normal checking still
reports their errors.

Versioned signature and body digests describe the original parsed declaration,
including generic bodies. Function headers include parameters, result,
capability, constraints, visibility and foreign ABI syntax. Ordered type fields
and enum variants contribute to their signatures. A scalar literal body edit
changes the body digest while keeping the signature and declaration ID stable.
Source-text, spelling and diagnostic revisions remain distinct observations;
none replaces fresh source reads, import resolution, checking or lowering.
The source-text digest hashes supplied decoded text encoded as UTF-8. Loader
`read_text()` normalizes newlines, so a CRLF-only byte change can retain this
identity. Existing semantic dependency checks pin raw bytes separately.

## Immutable checked function snapshots

`freeze_function(ir, name)` returns a deeply immutable `FunctionSnapshot` of a
function from an already checked/lowered `ProgramIR`.
`thaw_function(snapshot)` returns a detached mutable function node. Explicit
frozen records and immutable graph handles retain ordered fields, source-token
metadata and aliases without exposing references to the original builder.
Each thaw owns its mutable descendants independently of the builder and every
other thaw.

The snapshot includes the function's binding-table entries, their dependency
closure and checked function summaries. `freeze_functions(ir, names)` verifies
the program once and freezes a batch. `thaw_function_with_context(snapshot)`
returns independent function, binding-table and summary objects. Program-wide
statistics, declarations, imports and source-input tables remain outside the
snapshot. Reattachment still requires a validated environment; a snapshot
cannot authorize its own reuse.

## Stable IDs and checked dependencies

`ModuleLoader(stable_identities=True)` stamps primitive declaration identities,
signature/body hashes and per-declaration location revisions before renaming.
The parser's existing tokens supply these identities. Location changes cause
conservative misses even when semantic spelling is unchanged. The ordinary
loader remains unchanged unless opted in.

`lower(checker, stable_bindings=True)` assigns bindings a function-specific
positive integer namespace plus local ordinal. The full structural instance
identity is retained and hash-prefix collisions are rejected. Negative origin
sentinels retain their existing meaning. Generic identities use ordered concrete
substitutions, not generated specialization ordinals; unsupported nominal
identities fail closed. These IDs remain stable across unrelated declaration
insertions but are not a cross-machine disk-cache format.
A copy made for a closure or `for mut` call holds no declaration identity, since
several come from one declaration; its bindings take ordinary numbers.

`checked_function_dependencies(ir)` describes resolved callees, layouts,
generic sources and checked lifetime/effect metadata with deeply immutable
records. Missing identity or unsupported metadata requires whole-program
fallback. Syntax hashes alone never authorize semantic reuse.

## Experimental scalar-leaf reuse

`incremental_functions.FunctionReuseSession` is an opt-in strict-bootstrap
client. Run a client script with:

```sh
python3 -I -S crank_lang/incremental/compiler_bootstrap.py /absolute/path/client.py
```

The client may construct a session, call `compile(entry_path)`, and consume the
returned caller-owned `result.ir` or immutable `result.snapshots`. `clear()`
evicts retained functions; `close()` rejects subsequent requests. Only the
latest successful program's eligible entries remain retained; failed requests
do not replace them.

The supported slice contains non-generic scalar leaves and scalar callers of
generic targets with call-free source bodies. Call recipes record current
source revisions, concrete substitutions and first-request order. A hit registers
its concrete callees with the current Lowerer and remaps generated names when
necessary. A changed target revision causes a miss. Ordinary/builtin calls,
recursive generic calls, owners, aggregates, contexts and borrowed signatures
remain outside this reuse slice. Generic callees themselves are freshly checked.

A hit skips initial body lowering, concrete body rechecking and ownership for
that specific producer-owned body. Source checking, declaration/signature
validation and whole-program lifetime/provenance/effect/IR checks still run.
Matching fresh checked dependencies allow the previous immutable final snapshot
to be shared. A generated-name remap forces a fresh final snapshot for that
request. The updated body and recipes then support reuse on later requests.

Concrete functions outside that slice (aggregate, owning or borrowed
signatures, ordinary calls) are still source-checked and lowered on every
request, but their concrete recheck and ownership check are carried over from
the previous successful request when two things hold: the function's stamped
signature, body and location revisions are unchanged, and so is its declaration
environment. The interface revision digests every loaded module's source, in
load order, with only the bodies of non-generic functions cut out. A function's
environment is the part of it for its own module, the modules that one imports
(directly or not) and the ambient modules, with load positions and resolved
imports. Ambient are bundled modules, modules no import names, and modules that
spell `impl`, `trait`, `extern`, `unsafe` or a native allocator, with all they
import: those act on functions that never import them. An edit to an import,
type, enum, context, generic declaration, function signature or text outside
such a body therefore carries nothing in the modules that can see it. Copies
made for a closure or `for mut` call are never replayed or carried: their key
does not name the types their caller chose. Both checks read only the function's own lowered body,
declarations and callee signatures, so a callee body edit cannot change their
verdict. Generic specializations are always rechecked, because their concrete
check is their only type check. Liveness, origins, arena provenance, effects
and IR verification stay fresh, so lifetime and effect changes in a callee
body are still diagnosed in unchanged callers. `body_skips` and
`ownership_skips` count carried checks together with replayed bodies.

Only eligible functions are included in `result.snapshots`; requesting an
ineligible name through `snapshot(name)` raises `StopIteration`. Use the separate
public `freeze_functions` API if inspection requires all checked functions.
`eligible_functions`, `lowered_body_hits`, `snapshot_hits`, `snapshots_built`,
`body_checks`, `body_skips`, `ownership_checks` and `ownership_skips` describe
actual work in that request. They are outside the IR. Cached mutable body
compatibility copies remain; callers never receive cache-owned mutable graphs.

This is not completed per-module semantic caching. It does not persist to disk,
cache emitted code or skip source checking. These APIs are internal experimental
compiler-client interfaces, not an isolation boundary against arbitrary Python
code modifying the compiler. No speedup is implied by a cache-hit counter.

## Validation

`tests/test_semantic_identity.py` uses real parsed source declarations and actual
module loading/checking. It covers unrelated insertion, literal and generic
body changes, signature changes, immutable sidecar reuse without rebuilding,
explicit opt-in, same-size/same-mtime content edits, and stale import rejection.
It also checks trivia and diagnostic revisions, array-length spelling,
duplicate ambiguity, rejection of mutable public inputs, decoded newline
normalization, and one cold lexer call with none on a warm hit.

`tests/test_immutable_ir.py` freezes real checked/lowered IR containing an owner,
`try`, a borrowed parameter/call, aggregate field order and error handling. It
checks deep immutability, retained-builder mutation isolation, independent thaw
graphs with preserved aliases and ordering, and complete C output parity when
a thawed function is reattached to a fully freshly checked identical program.
It also attempts attribute mutation on frozen records, preserves a token-state
dictionary alias on thaw, and rejects unsupported or cyclic metadata.
Program source and analysis metadata remain fresh and unchanged by that local
replacement. These checks do not claim compatibility across semantic edits.

Run the focused representation tests with
`PYTHONPATH=tests python -m unittest -v test_semantic_identity test_immutable_ir`.

`tests/test_stable_function_ids.py` covers unrelated insertion, shadowing,
generic and nominal substitutions, import-order changes and diagnostic locations.
`tests/test_function_snapshot_context.py` checks detached binding and summary
metadata. `tests/test_incremental_functions.py` edits one real imported leaf,
asserts unrelated final snapshot object identity, instruments the skipped
lowering traversal, and compares complete IR, C outputs and Direct Wasm bytes
against fresh compilation. It also checks failed-request diagnostics, mutation
isolation and location changes. These are correctness tests, not timings.
