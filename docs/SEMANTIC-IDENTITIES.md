# Syntax identity and immutable function snapshot foundations

These opt-in foundations describe freshly parsed declarations and capture
already checked function IR. They do not authorize semantic-pass skipping,
validated-import reuse, function substitution across changed programs, or any
persistent cache.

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

The snapshot captures metadata reachable from that function. It does not
capture or validate independent program binding tables, analysis statistics,
source inputs, imports or declaration environments. Reattaching a thawed
function requires the same checked environment and binding identities. A
snapshot is a representation boundary, not a reuse decision or a proof that a
changed program is compatible.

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

Focused validation: all 16 tests pass with
`PYTHONPATH=tests python -m unittest -v test_semantic_identity test_immutable_ir`.
The requested neighboring parse-cache, semantic dependency/session, generic
data, private field and IR verification batch also passes all 69 tests.
