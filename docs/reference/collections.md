# Collections and qualified imports

Status: design settled by the owner on 2026-12-10; slices 1 and 2 are
implemented apart from the items listed under [Slices](#slices). The unit of checking and caching stays one file.

## Model

- **Collection.** A named root directory. Three ship with the compiler:

  | Collection | Contents | May depend on |
  | --- | --- | --- |
  | `base:` | Freestanding runtime: arenas, pools, slices, results, intrinsics. No OS. | nothing |
  | `core:` | Standard library: text, bytes, collections, io, fs, process; later `core:crank/*`. | `base:` |
  | `vendor:` | Audited, content-pinned C/Wasm FFI wrappers. | `base:`, `core:` |

  Further roots are named by the project (`--collection name=dir`). There is no
  registry and no network resolution.
- **Module.** One `.crk` file. A folder is only a namespace segment in an import
  path (`import "core:collections/map"`); a folder is never a compilation unit
  and has no flat shared scope.
- **No implicit context.** Allocators and capabilities stay explicit arguments.

## Import syntax

```
import "core:text"              // binds namespace text
import "core:collections/map"   // binds namespace map (last path segment)
import "core:bytebuf" as bytes  // binds namespace bytes
```

- The string is `collection:path`; `path` is `/`-separated identifiers.
- Imports are **qualified only**. A collection import has no selective form
  (`import "core:text".{Text}` is E290).
- Functions are called as `text.from_bytes(b)`; types are written `text.Text`
  and `lists.List(i32)` in type positions.
- A namespace is not a value: it cannot be passed, stored or printed (E294).
- A namespace name must be unique among the module's declarations, selected
  names and other namespaces, and a local binding may not shadow it (E293).
  Use `as` to resolve a clash.
- Importing the same file twice under two namespaces is legal and loads it once.

### Calls are qualified; no method syntax

The owner of a call `a.f(x)` is always a namespace: a module namespace
(`slab.verify(s)`), or a type-like namespace such as an enum or a context
(`Verify.verify(x)`, `Shape.Circle(r)`). `value.method()` is not call syntax.
Today the checker still accepts `value.f(x)` as `f(value, x)` (uniform call).
That form is deprecated by this document: slice 2 warns, a later slice
rejects it with E295. New library code must not use it.

## Visibility

- Declarations are private by default.
- `pub` replaces `export` as the visibility keyword, because `export` reads
  as a Wasm/C export. Entry-module ABI exports keep a distinct spelling, to be
  chosen with the interop design; until then `export` in an entry module keeps
  both meanings.
- `pub(package)` generalizes today's `export(core)`: the declaration is
  importable only by modules in the same package. A package is the directory
  that holds the file, with its subdirectories, inside one collection. Every
  current `core/*.crk` file sits directly in `core/`, so `export(core)` and
  `pub(package)` mean the same thing there today. `pub(package)` applies to
  functions, types, enums and contexts.
- Record fields keep the existing `private` marker.

Migration of the keyword (design only in slice 1, no source edits):

1. Parser accepts `pub` and `pub(package)` as synonyms of `export` and
   `export(core)`.
2. `export` on a non-entry declaration warns, with the fix in the hint.
3. One mechanical rewrite of `core/`, `examples/` and `tests/` after the six
   queued branches merge.
4. `export` outside its ABI meaning becomes an error.

## Resolution order

A collection import resolves in exactly one place:

1. Split `collection:path`. Unknown collection: E291.
2. `base:` admits only the modules listed in the mapping below: E292 otherwise.
3. The target is `<root>/<path>.crk`. Nothing beside the importer is searched,
   so a local `core/text.crk` cannot shadow `core:text`.
4. A missing file is E202, a cycle E201, as for any import.

Legacy selective imports (`import core.text.{Text}`, `import lib.{f}`) keep
today's order: beside the importer first, then the bundled `core.*` fallback
([SPEC.md, Modules and target contract](../../SPEC.md#modules-and-target-contract)).

Relative imports of project files keep the legacy form until slice 2 gives
every project an implicit root (working name `project:`, the directory of
the project config or of the entry file).

### Named roots

```
crank build main.crk --collection conofto=./packages --collection shared=../shared
```

```toml
# crank.toml, found by walking up from the entry file
[collections]
conofto = "packages"
shared = "../shared"
```

- CLI flags override the config file; paths in the file are relative to it.
- `project:` is implicit and cannot be rebound: it is the directory that holds
  the nearest `crank.toml` at or above the entry file, or the entry file's
  directory when there is none. `import "project:foo/bar"` binds `bar` from
  `foo/bar.crk` under that directory, from any file of the build.
- `base`, `core`, `vendor` and `project` cannot be rebound.
- Two names may not resolve to the same directory, so a file has one identity.
- A root must exist when the build starts; the table is fixed for the build.
- A table that breaks one of these rules is E296, reported at the first
  import that names a root outside `base:` and `core:`. The `[collections]`
  table is read only then. Every build looks for `crank.toml`, because its
  `[permissions]` table may limit a program without named roots (SPEC.md,
  "Permissions per library"; E410 and E414). Any other table is E414.

## Module identity and cache impact

- **Identity today:** the resolved absolute path of the file. Slice 1 keeps it,
  so `"core:text"`, `"base:pool"` and the legacy `core.text` spelling all name
  one loaded module, one set of generated names and one cache entry.
- **Identity with named roots (semantic session, implemented):** the
  dependency manifest key spells every source, import edge and search probe
  under a named root as `collection:path`, and the cached IR stores those
  paths as that pair. A build whose named root moved to a directory with the
  same contents is a session hit, and the IR it returns names the new
  location. `project:` stays absolute, as the entry path is. A source that
  spells such a path in its own text pins the snapshot to its table.
- **Identity with named roots:** `(collection, path)` plus the source digest.
  Generated names and incremental keys derive from that pair, not from the
  absolute path, so a checkout can move without invalidating its artifacts.
- **Search probes:** a legacy import records one `is_file` probe beside the
  importer, because a file created there changes the choice. A collection
  import has one candidate and records no probe
  (`resolver_freshness.ImportObservation.probes == ()`), so revalidating a
  session does less filesystem work per import, never more.
- **Sessions:** the import spelling is part of the importer's source, so it is
  already covered by the source digest. The collection table (name to resolved
  directory, in name order) joins the session key when named roots land;
  changing a root is a miss for the whole program.
- **Dependents:** a namespace binds the module's whole public surface, but the
  dependency edge stays per declaration: the resolver rewrites
  `text.from_bytes` to the same symbol a selective import yields, so emitted C
  and Direct Wasm are identical for the two spellings, and "changed
  dependents" does not widen to every user of the namespace.
- **Public surface changes:** adding a `pub` name cannot break a qualified
  importer (there is no flat scope to collide with), which is the reason
  selective imports are being retired.

## Mapping of the current `core/` files

Files do not move in slice 1. `core:<file>` resolves every row today;
`base:<file>` resolves the four base rows. The target path is where the file
lands once the queued branches are merged. Modules written for `base:` already
live in `base/` and have no `core:` spelling: `base:atomic`, `base:drop`,
`base:iter` and `base:wrapping`.

| File | Collection | Target import | Reason |
| --- | --- | --- | --- |
| `pool.crk` | base | `base:pool` | generational pool over buffers, no OS |
| `mem.crk` | base | `base:mem` | `mem.Error`, the failure of every allocation |
| `views.crk` | base | `base:slice` | slice helpers |
| `fixed_buffers.crk` | base | `base:fixed_buffer` | fixed-capacity storage |
| `bytebuf.crk` | core | `core:bytes/buffer` | growable byte buffer |
| `arena_bytebuf.crk` | core | `core:bytes/buffer` (merged: the allocator is an argument) | arena constructors |
| `bytes.crk` | core | `core:bytes` | byte parsing helpers |
| `text.crk` | core | `core:text` | validated UTF-8 text |
| `arena_text.crk` | core | `core:text` (merged) | arena constructors |
| `utf8.crk` | core | `core:text/utf8` | validation |
| `owned_list.crk` | core | `core:collections/list` | |
| `map.crk` | core | `core:collections/map` | |
| `set.crk` | core | `core:collections/set` | |
| `option.crk` | core | `core:option` | `Option(T)`, the shared optional value |
| `key_map.crk` | core | `core:collections/key_map` | |
| `key_set.crk` | core | `core:collections/key_set` | |
| `key_error.crk` | core | `core:collections/key_error` | the failures the keyed tables share |
| `config.crk` | core | `core:config` | |
| `config_arena.crk` | core | `core:config/arena` | |
| `config_hashed.crk` | core | `core:config/hashed` | |
| `io.crk` | core | `core:io` | the only module that uses `IO` |
| `shapes.crk` | core for now | moves to `examples/` | a sample, not library code |

Arena, slice, buffer and result primitives are compiler builtins today
(`arena`, `buffer_reserve`, `!T`). When they gain source modules they are
`base:arena`, `base:slice` and `base:result`. A base module importing a core
module is rejected once the files move; today none of the three does.

While both roots share one directory, `core:pool` also resolves. After the
move that spelling warns for one release and is then an unknown module.

## `vendor:`

Defined now; **no binding ships until a real program needs one**, and
`import "vendor:..."` is E291 until then. Each binding is one directory:

```
vendor/simdjson/
  vendor.toml
  simdjson.crk          # the safe wrapper: arena-scoped slices, explicit allocators
  include/simdjson.h
  lib/x86_64-linux/libsimdjson.a
```

```toml
# vendor.toml
name = "simdjson"
upstream = "https://github.com/simdjson/simdjson"
version = "3.9.4"
license = "Apache-2.0"
audited = "2026-12-10"

[[file]]
path = "include/simdjson.h"
sha256 = "<hex>"

[[file]]
path = "lib/x86_64-linux/libsimdjson.a"
sha256 = "<hex>"
target = "x86_64-linux"
```

- Every file the build reads is listed with its SHA-256; a mismatch or an
  unlisted file is a build error. The digests join the build key.
- Only the wrapper is importable; raw `extern "C"` declarations stay private
  to the binding's package.
- Wasm targets list a `.wasm` or `.a` built for wasm32, or the binding is
  unavailable for that target with a diagnostic naming it.

## `core:crank/*`

The self-hosted frontend lives in the standard library so the compiler, the
language server, the formatter and sandboxed validators share one parser:

| Module | Contents |
| --- | --- |
| `core:crank/token` | token kinds and spans |
| `core:crank/lexer` | [docs/internals/selfhost-lexer.md](../internals/selfhost-lexer.md) |
| `core:crank/ast` | syntax tree records, arena-allocated |
| `core:crank/parser` | [docs/internals/selfhost-parser.md](../internals/selfhost-parser.md) |
| `core:crank/ir` | typed IR, added with the checker port |

`core:crank` is one package: helpers shared between these files are
`pub(package)`. The modules take an explicit arena and use no `IO`, so they
build for freestanding Wasm. The compiler driver stays outside `core:`.

## Migration from selective imports

1. **Slice 1 (now):** both forms are accepted in the same file.
2. **Slice 2:** a legacy selective import of `core.*` warns with the qualified
   rewrite in the hint; `crank fix-imports` rewrites a file mechanically.
3. **After the queued branches merge:** `core/`, `examples/` and `tests/` are
   rewritten in one change together with the `pub` rename and the file moves.
4. **Removal:** selective imports and the `core.*` fallback are errors.

## Diagnostics

| Code | Case |
| --- | --- |
| E202 | collection module file not found |
| E204 | `ns.name` is not exported, or is exported only to its package |
| E290 | malformed collection import, including a selective form |
| E291 | unknown collection |
| E292 | module is not part of `base:` |
| E293 | namespace conflicts with a declaration, a selected name or another namespace, or a local shadows it |
| E294 | namespace used as a value, or `ns.Type` names an unbound namespace |
| E295 | reserved: `value.method()` call syntax |
| E296 | invalid collection table: a built-in name rebound, a root that is not a directory, or two names for one directory |
| E414 | a `crank.toml` that does not parse, cannot be read or is spelled in another case, or a bad `[permissions]` table (SPEC.md) |
| E806 | warning: legacy selective import of a bundled `core.*` module (on by default; `--no-deprecations` silences it) |
| E807 | warning: `export` or `export(core)`; write `pub` or `pub(package)` (`--deprecations`) |
| E808 | warning: a `value.method()` call that `method(value)` can replace; `Trait.method(value)`, `os.args` and `time.now` have no such form and do not warn (on by default; `crank fix-imports --calls` rewrites it) |
| E818 | warning: a source file still named `.uni`; rename it to `.crk` (on by default; `--no-deprecations` silences it) |
| E819 | warning: `export fn` in the entry module creates a `uni_` C symbol; write `export extern "C" fn` (native builds; `--no-deprecations` silences it; `crank fix c-exports` rewrites it) |

E2xx blocks by feature: E201-E207 modules, E210-E219 C interop, E220-E239 traits, E240-E249 handles, E250-E269 concurrency, E270-E279 context sets, E280-E289 sticky allocation, E290-E296 collection imports; E300-E309 is the `task_scope` concurrency proposal.

## Slices

**Slice 1 (implemented).**
- `import "core:<name>"`, `import "base:<name>"` and `as`, served from `core/`
  (`base:` also from `base/`).
- Qualified calls, including generic functions with type operands, and
  qualified types in type positions.
- E290 to E294, and E204/E202 for qualified names.
- Fixtures `tests/pass/collection-imports.crk`, `tests/reject/collection-*.crk`;
  tests in `tests/test_collection_imports.py` (four backends, identical emitted
  C and Direct Wasm for the two spellings, zero probes, session reuse).

Not in slice 1:
- `ns.Enum.Variant(...)`, `match` arms on a qualified enum, qualified record
  literals and `ns.Type` as a type operand in expression position.
- Folder paths: the grammar accepts `core:collections/map`, but no such file
  exists until the move.
- `--collection`, `crank.toml`, `vendor:`, `pub`, `pub(package)`, the
  warnings and the removal of `value.method()`.

**Slice 2 (implemented).**
- `--collection name=dir` on every `crank` command that compiles a file, and
  `[collections]` in `crank.toml`. The table joins the session key as
  `DependencyManifest.collections` (name and resolved directory, in name
  order; empty when no import names a root) and is compared again on every
  verified hit.
- `ns.Enum.Variant(...)`, `match` arms on `ns.Enum.Variant` and
  `ns.Enum(T).Variant`, record literals `ns.Type { ... }` and
  `ns.Type(T) { ... }`, and `ns.Type` as a type operand in expression position.
- `pub` and `pub(package)` are accepted next to `export` and `export(core)`.
  `pub(package)` applies to every exportable declaration and is importable
  from the declaring file's directory and its subdirectories.
- E806 for a legacy selective import of `core.*` from a module outside
  `core/`. The warning is opt-in (`--deprecations`) until the sources are
  rewritten, because every current program would report it.
- Tests in `tests/test_collection_roots.py`.

Later on slice 2: `crank fix-imports`, the `export` and `value.method()`
warnings, the implicit `project:` root and module identity by
`(collection, path)` landed. The deprecation warnings are numbered E806-E808
in the shared warning registry. `core/` and `examples/` use qualified
collection imports; emitted C and Direct Wasm are unchanged for every program
under `examples/` and `tests/pass/`. Selective imports stay accepted with the
opt-in E806 warning until `tests/` is rewritten.

Later still: `tests/` is rewritten (`tools/qualify_test_sources.py` for the
Crank embedded in Python tests, `crank fix-imports --calls` for the fixture
corpus), so E806 and E808 warn by default. They are collected from the
compile the command already runs (`modules.DeprecationSink`), not from a
second discover. E807 needs a lexical pass over every source and stays behind
`--deprecations`; `--no-deprecations` silences all three. Tests that pin the
legacy forms on purpose keep them: private-name selection (E204) and the
local `core/` shadow. Record patterns take the qualified spelling too
(`let text.Text {bytes: raw} = move t`), and private fields still answer
E206 through it.

**Slice 3.** Move files to the target layout, enforce the `base:` dependency
rule, rewrite sources, remove the legacy forms.
