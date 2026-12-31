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

  Projects name local roots in their manifests. Direct resolution also accepts
  `--collection name=dir`.
  [Local](../guides/local-dependencies.md) and [Git](../guides/git-dependencies.md)
  additions pin files in `crank.lock`. Import resolution is offline.
- **Module.** One `.crk` file. A folder is only a namespace segment in an import
  path (`import "core:map"`); a folder is never a compilation unit
  and has no flat shared scope.
- **No implicit context.** Allocators and capabilities stay explicit arguments.

## Import syntax

```
import "core:text"              // binds namespace text
import "core:map"               // binds namespace map
import "core:byte_builder" as bytes  // binds namespace bytes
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
(`Verify.verify(x)`, `Shape.Circle(r)`). `value.f(x)` is not call syntax (E295):
write `f(value, x)`.

## Visibility

- Declarations are private by default.
- `pub` replaces `export` as the visibility keyword, because `export` reads
  as a Wasm/C export. That is `export extern "C" fn` (SPEC.md, "C exports").
- `pub(package)` declarations are importable only by modules in the same
  package: the directory that holds the file, with its subdirectories, inside
  one collection.
- Record fields keep the existing `private` marker.
- `export` is accepted for functions and allocator descriptors only; on any
  other declaration, and with a scope, it is E002.

## Resolution order

A collection import resolves in exactly one place:

1. Split `collection:path`. Unknown collection: E291.
2. `base:` admits only the modules listed in the mapping below: E292 otherwise.
3. The target is `<root>/<path>.crk`, or `<root>/<path>.native.crk` and
   `<root>/<path>.wasm.crk` for a module with a file per target (SPEC.md, "Files for one
   target"). Nothing beside the importer is searched,
   so a local `core/text.crk` cannot shadow `core:text`.
4. A missing file is E202, a cycle E201, as for any import.

A selective import (`import lib.{f}`) names one file beside the importer; from a
bundled module it is E203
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

- By default CLI flags override the config file. Paths in a config file
  are relative to the directory that holds it.
- `project:` is implicit and cannot be rebound: it is the directory that holds
  the nearest `crank.toml` at or above the entry file, or the entry file's
  directory when there is none. `import "project:foo/bar"` binds `bar` from
  `foo/bar.crk` under that directory, from any file of the build.
- `base`, `core`, `vendor` and `project` cannot be rebound.
- Two names may not resolve to the same directory, so a file has one identity.
- A root must exist when the build starts; the table is fixed for the build.
- An invalid root table at an import is E296. Every build looks for
  `crank.toml` because its `[permissions]` table can limit a program
  without named roots. See [Permissions per library](../../SPEC.md#permissions-per-library).

### Transitive local roots

Set `transitive = true` under `[resolution]` in the entry manifest to use
the combined collection tables of all reachable local roots. The entry
must have a `[permissions]` table if the walk adds any indirect name.
Every importer can use every name. A name must have the same meaning
on every path, and `--collection` overrides are unavailable. The default
and `transitive = false` use direct roots only.

The entry's format 1 lock pins the combined table. Crank ignores dependency
locks and grants, including any nested `allow-c` and `allow-unsafe`.
See [using transitive roots](../guides/local-dependencies.md#use-transitive-local-roots)
for an example and migration steps.

## Pinned roots: `crank.lock` and `allow-unsafe`

Section 3 of `docs/design/tooling-design.md`, slice T-7.

```toml
[package]
name = "conofto"            # optional identifier
allow-unsafe = ["shared"]   # named roots that may contain unsafe or extern
allow-c = ["shared"]        # named roots whose C inputs may be linked
```

- `crank lock [PATH]` writes `crank.lock` beside `crank.toml`: the SHA-256 of
  every `.crk` file under each named root, hidden folders left out, sorted by
  root name then path. The scan accepts the suffix in any case and records
  each file's name exactly as it appears on disk.
  `project:` is not pinned, and a digest of the bundled
  `base:` and `core:` sources stands in the header. An `origin` line of a
  root is a note for readers and is copied from the previous lock.
  A root on another Windows drive or UNC share has no relative path.
  Its lock entry omits the path hint and still pins every file by digest.
  `crank sbom` uses the configured collection directory for such entries.
- `crank lock --check` writes nothing. It reports changes to the bundled
  compiler digest, each named root's path and tree digest, and individual files.
  It exits 1 when the lock is missing or would change and 2 when it cannot be read.
- `crank lock --check --json` prints one `crank.lock.check` object with
  `schema_version` 1. Its `status` is `current` (exit 0), `missing` or
  `stale` (exit 1), or `error` (exit 2). Only `current` sets `ok` to true.
  The `lock` field identifies the lock path when known. The `diagnostics`
  array includes any C input review notes and advice for repairing pins.
  When missing pinned caches prevent the check, `pending_caches` lists
  them in collection name order. Each entry has a `name`, a `kind` of
  `git` or `registry` and a `revision` with the locked commit or release.
  The array is empty on other results, including when a missing local
  directory blocks collection discovery.
  Each entry in `changes` has `kind`, `root`, `path`, `locked`, `current`
  and `message`. Fields without a value are null. The kinds are `compiler`,
  `root_added`, `root_removed`, `root_path`, `tree`, `source`, `c_input`
  and `layout`. For source and C input changes, `path` is relative to the
  root. A null `locked` digest means an addition and a null `current` digest
  means a removal. The command rejects `--json` without `--check` before
  writing anything.
- A digest is the SHA-256 of the bytes of a file as they are on disk. A build
  checks each file it read from a named root against the lock, with the bytes
  it parsed. No lock, a root or file missing from it, or a digest
  that differs is E802 at the import that reaches the file. Files that no
  import reaches are not hashed by a build.
- `--unlocked` skips that check for one command. `build --release --unlocked`
  prints a warning. No key in `crank.toml` does the same.
- A file of a named root with an `unsafe` block or an `extern` declaration
  is E805 at the import that reaches it, unless `allow-unsafe` lists the root.
  This holds for a root that only a dependency imports. `--unlocked` does not
  switch it off. `[permissions]` still decides what an allowed root may call
  (E410): `allow-unsafe` admits the code, the permission admits the use.
- A root with a `c-inputs.toml` links C objects or system libraries into the
  program. The lock pins that file and the objects under `c-inputs`, and the
  import that reaches the root is E805 unless `allow-c` lists it. `--unlocked`
  switches off neither. The rules are in SPEC.md, "C inputs of a library".
- A bad `[package]` table is E800: an unknown key, a value of the wrong type,
  or an `allow-unsafe` or `allow-c` entry that is `project`, listed twice or
  not a named root.
- Both checks apply to every program below a `crank.toml` that reads a named
  root, with or without `[package]`. A single file without a `crank.toml`,
  with roots from `--collection`, needs no lock and has no E805.
- A cached check or build is reused only under the same `[package]` table,
  the same root names and file digests in `crank.lock` and the same
  `--unlocked`. The path of a root is not part of it.
- A program that imports from no named root reads neither the lock nor
  `[package]`.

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
  importer, because a file created there changes the choice. Every import also
  records a probe for each file for a single target, so adding or removing one is a
  miss. The sources of all files of such a module are in the key, because a change of
  one can break the shared interface (E299).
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
live in `base/` and have no `core:` spelling: `base:atomic`, `base:cleanup`,
`base:iter`, `base:task`.

| File | Collection | Target import | Reason |
| --- | --- | --- | --- |
| `pool.crk` | base | `base:pool` | generational pool in the allocator it is given, no OS |
| `mem.crk` | base | `base:mem` | `mem.Error`, the failure of every allocation |
| `views.crk` | base | `base:slice` | slice helpers |
| `fixed_buffers.crk` | base | `base:fixed_buffers` | fixed-capacity storage in the allocator it is given |
| `byte_builder.crk` | core | `core:bytes/buffer` | growable byte buffer in the allocator it is given |
| `bytes.crk` | core | `core:bytes` | search, scanning and parsing helpers for bytes |
| `text.crk` | core | `core:text` | validated UTF-8 text |
| `utf8.crk` | core | `core:text/utf8` | validation, one character at a position |
| `owned_list.crk` | core | `core:collections/list` | |
| `map.crk` | core | `core:collections/map` | |
| `set.crk` | core | `core:collections/set` | |
| `option.crk` | core | `core:option` | `Option(T)`, the shared optional value |
| `key_map.crk` | core | `core:collections/key_map` | |
| `key_set.crk` | core | `core:collections/key_set` | |
| `key_error.crk` | core | `core:collections/key_error` | the failures the keyed tables share |
| `room_error.crk` | core | `core:errors/room` | `NoRoom`, too little output space |
| `full_error.crk`, `empty_error.crk` | core | `core:errors/full`, `core:errors/empty` | `Full` and `Empty` of a container or channel |
| `index_error.crk` | core | `core:errors/index` | `IndexOutOfRange` |
| `missing_key_error.crk` | core | `core:errors/missing_key` | `KeyNotFound`, without the limits of `key_error.crk` |
| `config.crk` | core | `core:config` | parser of the [configuration format](../reports/config-format.md); everything lives in the allocator it is given |
| `io.crk` | core | `core:io` | the only module that uses `IO` |
| `shapes.crk` | core for now | moves to `examples/` | a sample, not library code |

Arena, slice, buffer and result primitives are compiler builtins today
(`arena`, `buffer.reserve`, `E!T`). When they gain source modules they are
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
   rewrite in the hint.
3. **After the queued branches merge:** `core/`, `examples/` and `tests/` are
   rewritten in one change together with the `pub` rename and the file moves.
4. **Removal:** selective imports and the `core.*` fallback are errors.

## Diagnostics

| Code | Case |
| --- | --- |
| E202 | collection module file not found |
| E204 | `ns.name` is not exported, or is exported only to its package |
| E208 | a `core:` module whose runtime the platform of `--target` lacks, at its import |
| E209 | a `core:` module that only native builds have (`core:process`), in a Wasm build, at its import |
| E290 | malformed collection import, including a selective form |
| E291 | unknown collection |
| E292 | module is not part of `base:` |
| E293 | namespace conflicts with a declaration, a selected name or another namespace, or a local shadows it |
| E294 | namespace used as a value, or `ns.Type` names an unbound namespace |
| E295 | a function called on a value: `value.f(x)` is written `f(value, x)` |
| E296 | invalid collection table: a built-in name rebound, a root that is not a directory, or two names for one directory |
| E297 | a module has no file for the selected target, or the entry file is for another one |
| E298 | two files of a module serve one target: a plain file beside one for a single target |
| E299 | the files of a module declare different interfaces |
| E414 | a `crank.toml` that does not parse, cannot be read or is spelled in another case, or a bad `[permissions]` table (SPEC.md) |
| E800 | a bad `[package]` table |
| E802 | `crank.lock` missing or unreadable, a root or file missing from it, or a file digest that differs |
| E805 | `unsafe` or `extern` in a named root that `allow-unsafe` does not list, or C inputs of one that `allow-c` does not list |
| E823 | a bad `c-inputs.toml`, or an object it names that cannot be linked |
| E824 | a build finds no system library, or no object for this target, that fits `c-inputs.toml` |

E2xx blocks by feature: E201-E207 modules, E210-E219 C interop, E220-E239 traits, E240-E249 handles, E250-E269 concurrency, E270-E279 context sets, E280-E289 sticky allocation, E290-E296 collection imports, E297-E299 files for one target; E300-E309 is the `task_scope` concurrency proposal.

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

Later still: the old forms are errors (E203, E002, E295) and the warnings
E806-E808, their flags and `crank fix-imports` are gone. Record patterns take
the qualified spelling too
(`let text.Text {bytes: raw} = move t`), and private fields still answer
E206 through it.

**Slice 3.** Move files to the target layout, enforce the `base:` dependency
rule in the compiler, rewrite sources, remove the legacy forms. Until then
`tests/test_library_layers.py` holds the rule for the shipped modules.
