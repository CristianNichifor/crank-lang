# Fresh resolver observations

`resolver_freshness.capture_resolution(entry)` is an opt-in, parse-only discovery
API. It returns immutable records of source and import resolution inputs after
two complete fresh discoveries agree. `record.revalidate()` rediscovers the
whole graph and compares it with the record. It creates no files and performs
no persistent caching.

This record is not a semantic cache key or a successful compilation result.
Discovery can succeed for a program with private imports or type errors: normal
`compile_path` still performs all its checking, and lowering still performs all
its existing generic/lifetime/IR passes. No consumer skips a pass based on these
records. The existing semantic dependency manifest v1 API is unchanged.

The ordinary module loader and discovery share the same import-choice helper.
It evaluates the local candidate's `Path.is_file()` and uses builtin fallback
only for an unsuccessful `core.*` import. The helper does not inspect an unused
lower-priority builtin file. Its observer is optional, and ordinary compilation
uses no observer. Directories and dangling symlinks retain `is_file()` semantics;
filesystem exceptions are not converted into successful observations.

Each record retains absolute entry spelling and resolved identity, a versioned
resolver policy, and a versioned empty frontend option context. Unknown option
contexts fail closed. Sources retain first-visit module ordinals, resolved paths,
raw-byte SHA-256 and decoded-text SHA-256. Every selected source is read as raw
bytes once per discovery, decoded with Python's default text encoding and
universal newline handling, and parsed into a private AST. No AST survives in
the published record. Raw newline-only changes therefore invalidate identity
even when decoded source text is unchanged.

Import occurrences retain DFS encounter order, repeated edges, requested module
spelling, selective symbol order, importer ordinal/path, decoded-character token
file/span/line/column, ordered search probes and chosen spelling/resolved path
and ordinal. The search-probe list records the local candidate actually tested;
a selected builtin's regular-file check occurs on visit, as in the loader.
A new higher-priority local core shadow changes that negative probe. A deleted
shadow, directory becoming a file, dangling symlink becoming valid or selected
symlink retargeting likewise invalidates the record. Unused lower-priority file
changes and unrelated directory contents do not affect it.

Capture publishes only if a second complete discovery agrees with the first;
failed parsing, missing modules, cycles or changed records publish nothing.
Revalidation repeats every import choice and every selected source read. Same
size/mtime content edits, private or unused declarations, order changes and raw
newline changes are included. Parse/resolution failures propagate normal
frontend diagnostics; other mismatches raise `ResolutionChanged`. This does not
cache negative diagnostics or check privacy and type validity. Because discovery
omits module rewriting, privacy and semantic checks, it does not promise the
same first diagnostic for every invalid program: for example, a later missing
module can be observed before an earlier private import is rejected by ordinary
compilation. The normal compiler's diagnostic order remains unchanged.

These are cooperative local-edit checks at explicit validation points, not an
atomic filesystem snapshot or protection against adversarial file swapping.
Sequential discovery does not close every TOCTOU window. There is no captured
source handoff to checking yet, no post-check publication protocol and no
loaded-compiler session attestation. Integrating such a handoff requires a
separate design: discovery records alone never authorize semantic result reuse.
