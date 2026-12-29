# Tooling design: the `crank` command, manifest, lockfile, profiles, tests, formatter and compiler library

Status: partly built.

- Built: the `crank` command (T1), `crank.toml` with `[package]`, `[collections]`, `[build]` and
  `[target]`, [`crank env`](../reference/build-defaults.md#inspect-the-settings-with-crank-env),
  `crank.lock` and `crank sbom` (T4),
  offline builds (T5), test blocks on four backends (T7), property tests with
  [`core:property`](../reference/property.md) (T8), `crank fmt` and `crank fix` (T9), `crank lsp`,
  and `build.json` with `--reproduce-check` and E817.
- Not built: the `[test]` table, the `vendor:` checks E811 and E812, and the compiler
  as a library (T10, `core:crank`).

Written 2026-12-10 from `origin/dev` at 3db5a65. It supersedes sections 1 to 3 of the first tooling
plan of that day, which never reached `dev`, where they conflict with the owner decisions of
2026-12-10: collections instead of dependency names, no registry, qualified imports, one failure
rule, one memory bound.

Debug information, the documentation generator and the self-hosting stages of
that plan stand.

Every claim about current behaviour cites file:line in this tree, or
`branch:file` for a queued branch. Claims about other languages carry a URL.
"Verified" means the page was fetched on 2026-12-10 and the stated fact was
on it; "unverified" means the claim is from memory and the URL is where to
check it.

## Project workflow update, 2026-12-22

The [general-purpose plan](general-purpose.md) revises T3 below.
Explicit `crank add` accepts a local directory, a Git repository at a
full commit or a [local registry](../guides/local-registry.md) release. T4 and T5 still apply to builds. See [Git sources](../guides/git-dependencies.md)
for offline restoration. The registry selects stable versions of standalone
collections. Transitive dependency solving remains proposed.

## Decisions in one page

| # | Decision |
| --- | --- |
| T1 | The user command is `crank`. `crank` stays as an alias with the same argument parser until the queued branches merge, then is removed. |
| T2 | `crank.toml` is the only project file. It holds `[package]`, `[collections]`, `[build]`, `[target.<name>]` and `[test]`. A command-line flag always overrides it. Nothing is read from the environment. |
| T3 | A dependency is a directory named as a collection root. Only explicit commands fetch Git sources or publish and install versioned local collections. |
| T4 | `crank.lock` records the SHA-256 of every file a build may read from a root outside the project. Builds verify, and never write, the lock. |
| T5 | Every build is offline. There is no `--offline` flag because there is no online mode. |
| T6 | "Profile" means resource profile only: `hosted`, `bounded`, `freestanding`. Optimisation is `--release`, never a profile. |
| T7 | `test "name" { }` blocks are the test framework. `crank test` runs each test on all four backends and fails on any disagreement. |
| T8 | A property test is a test block with one `testing.Random` parameter. The generator is specified bit for bit, so all backends see the same inputs. |
| T9 | `crank fmt` has one layout and no options and never changes the token sequence. `crank fix <rule>` is the only command that rewrites tokens; `fix-imports` becomes `crank fix imports`. |
| T10 | The frontend is a library, `core:crank/*`, taking an explicit arena and no `IO`. The language server calls the real checker; there is no second analyser. |
| T11 | Diagnostics take E800, E802, E805 to E817 from the E800-E819 block. |

## Goals, tied to Crank's

| Crank goal | What tooling must do |
| --- | --- |
| Performance beating C, Rust, Go, Zig | No tooling feature adds an instruction to a program that does not use it. Lock verification, tests and `core:testing` are absent from a normal build artifact. Tooling's own time is measured with `crank profile --compiler` (`crank.py:247`). |
| Safety | A build reads only pinned bytes from outside the project; `unsafe` in a pinned root is visible at the root manifest (E805). |
| Zero cost when unused | A project with no `crank.toml` and no named root never looks for one (`docs/reference/collections.md`). No lock, no hashing. |
| Explicit allocators and capabilities | Tests get no ambient authority. `core:crank` functions take an arena argument. No tool reads the environment for behaviour. |
| One `try` failure rule | A test fails at the `try` line that failed. Library APIs in `core:crank` and `core:testing` return `E!T` at the call that can fail; nothing is sticky. |
| Qualified calls | `testing.next_i32(r, 0, 9)`, `parser.parse_file(arena, tokens)`. No `r.next()`. |
| No hidden intent in naming | One word, one meaning (T6). Commands that change files say so (`fix`, `lock`); commands that only read never write. |

## What exists today

| Area | State | Evidence |
| --- | --- | --- |
| Command | `./crank <command> FILE`; commands `run check test ast tokens ir effects build call verify profile demo play playground` | `crank.py:203-255` |
| Imports | selective only, `import module.path.{a,b}`; resolved beside the importer, then bundled `core.*` | `SPEC.md:52-53`, `SPEC.md:528`, `crank_lang/frontend/modules.py:117-129`, `crank_lang/frontend/modules.py:241-242` (E203) |
| Collections | `import "core:text"`, `--collection NAME=DIR`, `[collections]` in `crank.toml`, implicit `project:` | queued: `docs/reference/collections.md`, `feat/collections:crank.py:200-202` |
| Manifest | only the `[collections]` table, on `feat/collections`; nothing on `dev` | as above |
| Lockfile | none. Native foreign objects are hashed and re-checked after staging | `crank_lang/backends/c/native_build.py:295-322`, `crank_lang/backends/c/native_build.py:477-489` |
| Source snapshots | a build records SHA-256 of each source text it read | `crank_lang/backends/c/backend.py:1607` |
| Profiles | `hosted` and `freestanding`; freestanding requires `--target wasm` | `crank_lang/backends/shared/resource_profile.py:12`, `crank_lang/backends/shared/resource_profile.py:24-28`, `crank.py:213` |
| Memory bound | `--wasm-memory-pages` on `dev`; `--memory-limit` queued | `crank.py:215`, `feat/memory-limit:crank.py:216-227` |
| Tests | `test "name" { block }` parses to a `test` node; lowering turns each into a parameterless `void` function `__test_<i>` with no context; both Wasm and native manifests export them | `crank_lang/frontend/frontend.py:586-589`, `crank_lang/ir/ir.py:383-390`, `crank_lang/backends/c/backend.py:1470`, `crank_lang/backends/direct_wasm/direct_wasm.py:352-353` |
| Test runner | `crank test --backend interpreter|native|wasm|direct-wasm|all`. `all` runs interpreter, native and Clang Wasm; **Direct Wasm is not in `all`**. Each native test is one `./crank call` process | `crank.py:209`, `crank.py:343-347` |
| Compile-fail fixtures | files with a first line `// expect: E172`, collected by the conformance gate | `tests/reject/*.crk`, `tools/checks/conformance.py:194-196` |
| Fuzzing | seeded generator of whole programs, run on all four backends, output and outcome compared, with a minimiser | `tools/checks/fuzz_differential.py:1-10`, `:361`, `:411`, `:438`, `:473` |
| Formatter | none. The lexer keeps a lossless token stream | `crank_lang/frontend/frontend.py:370`, `crank_lang/frontend/frontend.py:425`, `crank.py:290-292` (`tokens` command) |
| fix-imports | `crank fix-imports [paths] --check` | queued: `feat/collections:crank.py:261-263`, `feat/collections:fix_imports.py` |
| Compiler as library | Python only: `compile_path`, `SemanticSession`. Crank-side: `selfhost/lexer.crk`, `selfhost/parser.crk` | `crank_lang/frontend/modules.py:403`, `crank_lang/incremental/semantic_session.py:132`, `selfhost/` |
| Debug flags | native C is always compiled with `-g`; no `-ffile-prefix-map` appears in `crank_lang/backends/c/backend.py` or `crank_lang/backends/c/native_build.py` | `crank_lang/backends/c/backend.py:1740`; `grep -n file-prefix-map crank_lang/backends/c/backend.py crank_lang/backends/c/native_build.py` returns nothing |

Not checked for this design: whether a `--release` build drops unreferenced
`__test_` functions from the artifact, and whether two native builds of one
source from two checkout paths are byte-identical. Slice 1 measures both.

## 1. The `crank` command (T1)

`crank` becomes `crank`. The name `uni` describes nothing the user does and
does not match the language name; the SPEC title is already "Crank language
specification" (`SPEC.md:1`).

Rules:

1. `crank` is a launcher that calls the same `main()` as `crank` (`crank.py:200`).
   `crank` keeps working, with the same parser, until the six queued
   branches merge; it is then deleted in one commit. No file moves before that.
2. A command either reads or writes, and its name says which. `check`, `test`,
   `fmt --check`, `fix --check`, `lock --check` never write outside the
   output directory. `fmt`, `fix` and `lock` write source-controlled files and
   print each path they changed.
3. With no FILE, a command uses `[build] entry` of the nearest `crank.toml`.
   A build with no manifest needs a FILE. For inspection in an empty
   directory, `crank env` reports defaults for `main.crk`.
4. Compiler-developer commands move under `crank dev` so the user surface
   stays small.

| Command | Does | From today |
| --- | --- | --- |
| `crank check [FILE]` | parse, resolve, type-check, profile-validate; no artifact | `check` (`crank.py:203`) |
| `crank run [FILE] [--backend B]` | build and run `main` | `run` |
| `crank build [FILE or TARGET]` | write artifacts and evidence files | `build` (`crank.py:210-229`) |
| `crank test [PATH] [--backend B] [--filter TEXT] [--seed N] [--count N]` | run test blocks, section 5 | `test` (`crank.py:203-209`) |
| `crank fmt [PATHS] [--check]` | canonical layout, section 6 | new |
| `crank fix <rule> [PATHS] [--check]`, `crank fix --list` | named mechanical rewrites, section 6 | `fix-imports` (queued) |
| `crank lock [--check]` | write or verify `crank.lock`, section 3 | new |
| `crank env [FILE] [--json]` | inspect the [effective build settings](../reference/build-defaults.md), their sources, collection roots, backends and host tools | built |
| `crank lsp` | language server on stdio, section 7 | new |
| `crank profile FILE` | allocation, function and compiler-phase profiles | `profile` (`crank.py:242-251`) |
| `crank dev tokens|ast|ir|effects FILE` | dumps | `crank.py:203` |
| `crank dev verify|demo|play|playground|call|fuzz` | conformance gate, demos, export call, program fuzzer | `crank.py:230-255`, `tools/checks/fuzz_differential.py` |

Flags shared by every command that compiles: `--collection NAME=DIR`,
`--profile`, `--memory-limit`, `--release`,
`--unlocked`, `--json`. `--backend` takes `interpreter`, `native`, `wasm`,
`direct-wasm` or `all`, and `all` means four, which fixes the gap at
`crank.py:344`.

Compared:

| Tool | Shape | Source |
| --- | --- | --- |
| Go | one `go` command: build, test, fmt, vet, mod | https://pkg.go.dev/cmd/go (unverified) |
| Rust | `cargo` over `rustc`; fmt and clippy are separate binaries behind subcommands | https://doc.rust-lang.org/cargo/commands/ (unverified) |
| Zig | one `zig` binary: build, test, fmt, fetch; the build is a Zig program | https://ziglang.org/learn/build-system/ (verified: `--fetch` and `--system` options exist) |
| Odin | one `odin` binary: build, run, check, test; no package manager by design | https://odin-lang.org/docs/overview/ (verified: `core:` prefix marks a collection and an unprefixed import is relative to the file; the rest unverified) |
| C | no standard driver; Make, CMake, Meson, vcpkg, Conan | https://cmake.org/cmake/help/latest/ (unverified) |

Crank follows Go and Odin: one binary, no build scripts. A build never runs
project code, which Cargo `build.rs` and `build.zig` both do (unverified,
https://doc.rust-lang.org/cargo/reference/build-scripts.html).

## 2. `crank.toml` and collection roots (T2, T3)

Found by walking up from the entry file, as `feat/collections` already does
for `[collections]` (`docs/reference/collections.md`). TOML 1.0.

```toml
[package]
name = "conofto"            # identifier; names the package in diagnostics and the lock
allow-unsafe = ["shared"]   # pinned roots allowed to contain unsafe or extern (E805)

[collections]               # feat/collections, unchanged
shared = "../shared"
parsers = "third_party/parsers"

[build]                     # defaults for every target
entry = "src/main.crk"
profile = "hosted"          # hosted | bounded | freestanding
backends = ["native", "direct-wasm"]

[target.plugin]             # crank build plugin
entry = "src/plugin.crk"
profile = "freestanding"
backends = ["direct-wasm"]
memory-limit = "1MiB"

[target.service]
profile = "bounded"
memory-limit = "64MiB"
release = true

[test]
backends = ["interpreter", "native", "wasm", "direct-wasm"]
count = 100                 # iterations of each property test
steps = 200000              # interpreter step budget (crank.py:207)
```

Rules:

1. Unknown tables or keys, or a value of the wrong type, are E800 at the key.
   `[collections]` errors stay E296. There is no forward-compatible "ignore
   unknown keys": a typo must not change a build silently.
2. Precedence: flag, then `[target.<name>]`, then `[build]`, then the built-in
   default. `crank env` prints the value and which of the four supplied it.
3. Both `crank build file.crk` and `crank env file.crk` consult the nearest
   manifest for build defaults, even for an entry with no named imports.
4. Every value that changes an artifact joins the session key next to
   `DependencyManifest.collections` (`docs/reference/collections.md`).
5. There is no `[dependencies]` table, no version field and no URL the
   tool acts on. A root may carry `origin = "<url>#<revision>"` in the lock as
   a note for humans (section 3); the tool never opens it.
6. A package is the tree under one root. `pub(package)` keeps its meaning
   from `docs/reference/collections.md`.

Compared: Cargo.toml and go.mod name versions and let the tool resolve and
download (https://doc.rust-lang.org/cargo/reference/manifest.html,
https://go.dev/ref/mod, both unverified for this sentence). Zig's
`build.zig.zon` names a URL and a content hash per dependency (unverified,
https://ziglang.org/learn/build-system/ did not show it when fetched). Odin
has no manifest; roots are passed as `-collection:name=path` (unverified,
https://odin-lang.org/docs/overview/). Crank takes Odin's roots and adds what
Odin leaves out: a file so the roots are not retyped, and a lock so their
content is pinned.

## 3. `crank.lock`, `vendor:` pinning and offline builds (T4, T5)

### What is pinned

| Root | Pinned by | Why |
| --- | --- | --- |
| `project:` | nothing; it is the code under edit | version control already tracks it |
| `base:`, `core:` | the compiler identity (commit and source digest) recorded in the lock header | they ship with the compiler |
| `vendor:<binding>` | its `vendor.toml` file list (`docs/reference/collections.md`) **and** the digest of that `vendor.toml` in the lock | the file list pins the bytes; the lock pins the list |
| every named root | per-file SHA-256 in the lock | it is code from outside the project |

### Format

```toml
# crank.lock: written by "crank lock"; do not edit
lock = 1
compiler = "crank 0.x <commit>"

[[root]]
name = "shared"
path = "../shared"
origin = "https://git.example/shared#3ddf8b8"   # optional note, copied from the previous lock; never fetched
tree = "sha256:<hex over the sorted 'path<TAB>digest' lines below>"
files = [
  ["text/wrap.crk", "sha256:<hex>"],
  ["text/width.crk", "sha256:<hex>"],
]

[[vendor]]
name = "simdjson"
manifest = "sha256:<hex of vendor.toml>"
```

Rules:

1. `crank lock` refreshes all roots. [`crank add`](../guides/local-dependencies.md)
   can pin one local root. The lock hashes every `.crk` file under each
   named root and each used vendor binding's `vendor.toml`. Output is sorted
   by name then path, with `
` line ends, so the file is byte-stable.
2. A build that reads a file from a named root or a vendor binding checks
   that file's digest against the lock **when it reads it**, using the bytes
   it then parses. Cost is one SHA-256 per file read, which the build already
   pays for its source snapshot (`crank_lang/backends/c/backend.py:1607`). Files never imported are
   never hashed by a build.
3. No lock, a root or file missing from it, or a digest that differs: E802,
   naming the path and both digests. An unlisted file read from a vendor
   binding, or a `vendor.toml` file digest mismatch: E811.
4. `--unlocked` skips rule 3 for one command. The evidence file records
   `"locked": false` and `crank build --release --unlocked` prints a
   warning. There is no manifest key for it: an unpinned build is a choice
   made at the keyboard each time.
5. `crank lock --check` recomputes everything and exits 1 on any difference,
   for CI. It is the only command that hashes files a build does not read.
6. A pinned root may contain `unsafe` blocks or `extern "C"` declarations
   (`SPEC.md:719-737`) only if the root manifest lists it in
   `[package] allow-unsafe`: E805 otherwise, reported at the import that
   reaches the file. Bundled `vendor:` bindings are exempt: they are audited
   by definition and their wrapper is the only importable part.
7. One name, one directory, one content. Two versions of a package in one
   build cannot be expressed, so there is no diamond problem and no solver.

### Offline and reproducible

A build opens no socket. That is not a mode: no code path in the compiler
fetches (`grep -n "urllib|http|socket" crank crank_lang/frontend/modules.py crank_lang/backends/c/backend.py` is the
slice-1 check, to be recorded in CI).

"Reproducible" is defined as: same compiler commit, same `crank.toml`, same
`crank.lock`, same project sources and same flags give

| Backend | Guarantee | State |
| --- | --- | --- |
| Interpreter | same output and same step count | holds by construction; no artifact |
| Direct Wasm | byte-identical `.wasm`, on any machine and checkout path | the emitter is pure Python over sorted inputs; to be measured in slice 1 |
| Native C, Clang Wasm | byte-identical emitted C; byte-identical binary given the same Clang version, system headers and target | holds across source, output and working folders for release builds (`tests/test_reproducible_builds.py`). A debug build also holds the path of its sources, for trap reports |

The evidence file `build.json`, next to `module.profile.json` and
`module.memory.json` (`crank_lang/backends/shared/resource_profile.py:19-20`), records compiler
identity, Clang version, flags, lock digest, `locked`, and the digest of every
input and output. `crank build --reproduce-check` builds twice into separate
directories and compares; a difference is E817 naming the first differing
artifact.

State: a Wasm build writes `build.json` too: the Clang backend records its one compile-and-link
command with the `-Wl,` options of wasm-ld (it passes no stack size, so the record says
`wasm-ld default`), and the Direct backend, which runs no tool, records its options and its
64 KiB stack. A hosted native build writes `build.json` (`crank_lang/backends/c/build_facts.py`) with
the compiler's `git describe`, the Clang version, host and target, the compile command and each
link command, the hardening record, and the SHA-256 of every module read and file written. It
has sorted keys, no time and no folder of the machine, so two release builds in two folders
write the same bytes (`tests/test_build_facts.py`). `module.ir.json` names a source file as the
facts do (`part.crk`, `core:bytes.crk`), so it has a digest too. The inputs include the files of
`runtime/c` that the program's C holds. The linker's job count is left out. `module.d` of a static library is a
make rule over real paths, so it has no digest; `module.c` of a debug build still names source
folders, and its digest follows them. Still open: the lock digest and
`locked` (T-7), a digest of the compiler's own sources for an edited checkout (today only
`-dirty`), freestanding native objects and `--emit c`, `--reproduce-check` and E817.

Compared:

| Tool | Pin | Offline | Source |
| --- | --- | --- | --- |
| Cargo | `Cargo.lock` with a checksum per registry crate | `--locked` errors if the lock would change; `--offline` forbids the network; `--frozen` is both | https://doc.rust-lang.org/cargo/commands/cargo-build.html (verified for the three flags; checksum claim unverified) |
| Go | `go.sum` holds module hashes | `-mod=vendor`: "the go command will not use the network or the module cache"; `-mod=readonly` is the default and errors if `go.mod` needs an update | https://go.dev/ref/mod (verified for both `-mod` values; `go.sum` content unverified) |
| Zig | content hash per dependency in `build.zig.zon` | `--system [pkgdir]` disables package fetching | https://ziglang.org/learn/build-system/ (verified for `--system`; hash field unverified) |
| Odin | none; `vendor:` ships in the compiler distribution | always offline | https://odin-lang.org/docs/overview/ (unverified) |
| C | none in the language; Nix, Bazel or vendored tarballs | depends on the build system | no single source; unverified |

Crank's default is Cargo's `--frozen` and Go's `-mod=vendor`, with no other
mode to fall back to.

## 4. Build profile selection (T6)

Semantics of the three profiles are fixed in
`docs/design/memory-design.md`. This section decides only
how one is chosen.

1. Selection: `--profile`, else `[target.<name>] profile`, else
   `[build] profile`, else `hosted`. Never the environment, matching
   docs/design/memory-design.md ("No profile is read from the environment").
2. `bounded` requires a memory limit from the flag or the manifest: E810 when
   absent, and E810 when `--memory-limit` and `--wasm-memory-pages` are both
   given and disagree. The limit is written with units (`64MiB`); a bare
   number is rejected so nobody guesses bytes or pages.
3. An invalid combination is E809 before any compilation: `freestanding`
   with a non-Wasm backend (today a `ValueError`, `crank_lang/backends/shared/resource_profile.py:27-28`),
   an unknown profile or an unknown target name.
4. Source never tests the profile. There is no `when PROFILE == ...`. A
   library works under a profile because of what it reaches, not what it
   asks; `crank check --profile freestanding` is how a library proves it.
5. `[package] profiles = ["freestanding", "hosted"]` is a promise, checked by
   `crank test`, which runs `check` once per listed profile. It grants nothing.
6. The word "profile" is not used for optimisation level, for
   `crank profile` output files, or for anything else in flags and manifest
   keys. `crank profile` (the measuring command) keeps its name as a verb;
   its flags do not use the noun.

Compared: Cargo profiles are optimisation settings (`dev`, `release`)
(https://doc.rust-lang.org/cargo/reference/profiles.html, unverified); Zig
selects `-O Debug|ReleaseSafe|ReleaseFast|ReleaseSmall` and a `-target` triple
with `freestanding` as an OS (https://ziglang.org/documentation/master/,
unverified); Rust uses `#![no_std]` in source
(https://doc.rust-lang.org/reference/names/preludes.html#the-no_std-attribute,
unverified); C uses `-ffreestanding`
(https://gcc.gnu.org/onlinedocs/gcc/Standards.html, unverified). Crank keeps
the choice out of source entirely, so one library file serves all three.

## 5. Tests in the language (T7, T8)

### Unit tests

```
import "core:text"

test "wrap keeps short lines" {
    let line = try text.wrap_line(scratch, "abc", 10)
    assert_equal(line.length, 3)
}

test "reads its input" using IO {
    mut heap = system_allocator()
    let bytes = try io.read_all(mut heap)
    assert_equal(bytes.length, 0)
}
```

(Sketches show intent; `scratch` and `text.wrap_line` are illustrative.)

1. Syntax is today's (`crank_lang/frontend/frontend.py:586-589`). A test lives in the module it
   tests and sees its private declarations, since file = module.
2. A test body is a `E!void` function body. Today it is lowered as `void`
   (`crank_lang/ir/ir.py:388`), so `try` cannot be used at test top level; that changes.
   A failed `try` fails the test at that line with the error text. A failed
   `assert`/`assert_equal` (`SPEC.md:612`) or any checked trap fails it too.
3. No ambient authority. A test that needs `IO` writes `using IO` after the
   name and the runner supplies it (stdin is empty, stdout is captured).
   Today tests get `"using": None` (`crank_lang/ir/ir.py:388`). A context the runner
   cannot grant under the selected profile is E814. Allocators are obtained
   in the body exactly as in any function; `--memory-limit` applies.
4. Test names are unique within a module: E813. The stable identity of a
   test is `<module path>::<name>`, not its index `__test_<i>`
   (`crank_lang/ir/ir.py:389`), so adding a test does not rename the others in reports.
5. **Zero cost when unused.** `crank build` and `crank run` do not lower test
   blocks at all: no `__test_` function, no export, no manifest entry. Today
   they are lowered in every build (`crank_lang/ir/ir.py:383-390`) and exported
   (`crank_lang/backends/c/backend.py:1470`, `crank_lang/backends/direct_wasm/direct_wasm.py:352`). `core:testing` reachable from a
   non-test entry point is E815.
6. `crank test` with no path runs every test under `project:`; with a file
   or directory, those. Tests in named roots and in `core:` run only when
   their path is given. Each module with tests is its own program.
7. **Four backends, one verdict.** For each selected backend the runner
   records outcome (pass, failed `try`, trap) and captured output bytes. A
   test passes only if it passes everywhere and the bytes agree. A
   disagreement is reported as `DIVERGED` with the per-backend results, using
   the comparison of `tools/checks/fuzz_differential.py:438`; trap text and signals are
   not compared, as there (`tools/checks/fuzz_differential.py:6-7`).
8. A backend that cannot run a module (a vendor C binding off native, a
   freestanding-only target off Wasm) is printed as `SKIP [backend] reason`
   and counted. A skip is never silent, and `--require-all-backends` turns
   skips into failures for CI.
9. Compile-fail tests stay files: first line `// expect: E###` under a
   `reject/` directory (`tools/checks/conformance.py:194-196`). `crank test` runs them
   and requires exactly that code.

### Property tests

```
import "core:testing"

test "reverse twice is identity" (r: mut testing.Random) {
    mut items = [16]i32 { 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0 }
    let count = testing.next_usize(r, 0, 16)
    testing.fill_i32(r, mut items, count)
    ...
}
```

1. A test with exactly one parameter of type `mut testing.Random` is a
   property test. Any other parameter list is E813.
2. `testing.Random` is a plain record in `core:testing`: 256 bits of
   state and a `size` field. It allocates nothing and needs no capability,
   so property tests run under `freestanding`.
3. The generator is specified exactly (SplitMix64 seeding xoshiro256**,
   https://prng.di.unimi.it/, unverified) and written in Crank with wrapping
   operations stated explicitly, so the four backends draw identical values.
   Property tests are therefore differential tests with no extra machinery.
4. Draw functions are qualified and bounded:
   `testing.next_i32(r, low, high)`, `testing.next_usize`, `testing.next_bool`,
   `testing.fill_bytes(r, mut view)`, `testing.fill_i32`. Collection lengths
   are drawn below `r.size`.
5. The runner calls the test `count` times. Iteration `i` uses the seed
   `hash(base seed, test identity, i)` and a size that grows from 1 to the
   maximum over the run. The base seed defaults to 0: a plain `crank test` is
   deterministic. `--seed N` changes it; CI may pass a fresh one and must
   print it.
6. On failure the runner reruns the same seed with the size halved until
   the test passes, and reports the smallest failing `(seed, size)` with the
   command that replays it:
   `crank test FILE --filter "reverse twice" --seed 0x9e37... --size 3`.
7. Failing pairs are appended to `testdata/seeds.toml` beside the module and
   replayed first on every later run, the model of Go's `testdata/fuzz`.
   `crank test` writes this one file and prints its path; `--no-record`
   suppresses it.

Reuse of the fuzz infrastructure, concretely: the four-backend executor
(`tools/checks/fuzz_differential.py:411`), the divergence grouping (`:438`), the
seed-range, `--jobs` and JSON report handling (`:508-522`) move into one
runner module used by both `crank test` and `crank dev fuzz`. The program
generator (`:51`, `:361`) and source minimiser (`:473`) stay
compiler-fuzzing tools; they generate programs, not inputs.

Compared:

| Tool | Unit tests | Property or fuzz | Source |
| --- | --- | --- | --- |
| Go | `func TestXxx` in `_test.go` | `func FuzzXxx(f *testing.F)`, `f.Add`, `f.Fuzz`; failing inputs saved under `testdata/fuzz/FuzzXxx/` and rerun by `go test`; `go test -fuzz=FuzzXxx` | https://go.dev/doc/security/fuzz/ (verified) |
| Rust | `#[test]` functions, `cargo test` | external crates: proptest, quickcheck, cargo-fuzz | https://doc.rust-lang.org/book/ch11-00-testing.html, https://github.com/proptest-rs/proptest (unverified) |
| Zig | `test "name" { }` blocks, `zig test`; `try` in a test fails it | `std.testing.fuzz`, in progress | https://ziglang.org/documentation/master/#Zig-Test (unverified) |
| Odin | `@(test)` procedures taking `^testing.T`, `odin test` | none built in | https://odin-lang.org/docs/testing/ (unverified) |
| C | none; Unity, Check, libFuzzer | libFuzzer, AFL | https://llvm.org/docs/LibFuzzer.html (unverified) |

Crank matches Zig's block form and `try` rule and Go's recorded failing
inputs. What none of the five do is run every test on several backends and
compare; that is the point of Crank's runner.

## 6. Formatter and `fix` (T9)

### `crank fmt`

1. One layout, no options, no configuration key in `crank.toml`.
2. It prints from the lossless token stream (`crank_lang/frontend/frontend.py:370`) and the
   AST's nesting. It may change whitespace and line breaks only.
3. Acceptance contract, checked for every fixture in the tree, from
   section 2 of the first tooling plan:
   (a) the non-whitespace token sequence of `fmt(s)` equals that of `s`;
   (b) `fmt(fmt(s)) == fmt(s)`; (c) the lowered IR of `fmt(s)` equals that
   of `s`.
4. Imports occupy a source line (`SPEC.md:52`) and a bare `return` ends at a
   newline (`SPEC.md:52`), so newlines are significant in places: the
   formatter never joins or splits a line where the grammar reads the
   newline. Contract (c) is the guard.
5. A file that does not lex or parse is left unchanged and its diagnostic is
   printed. `fmt --check` exits 1 if any file would change.
6. It does not sort or remove imports: that changes tokens, so it is a
   `fix` rule.

### `crank fix <rule>`

1. Each rule is a named, mechanical, meaning-preserving rewrite tied to one
   deprecation warning. `crank fix --list` prints rule, warning code and
   the version that removes the old form.
2. The first rules, `imports` (selective `core.*` imports) and
   `method-calls` (`value.method()`), went away with the forms they rewrote.
3. A rule that cannot prove the rewrite keeps meaning at some site leaves
   that site alone and reports E816 there with the reason; it never guesses.
4. `crank fix` output is formatted. `crank fmt` never applies a fix.
5. `crank fix-imports` stays as an alias for `crank fix imports` for as
   long as `crank` exists.

#### Implemented: the syntax rules

`crank fix RULE [PATHS] [--check | --diff]` and `crank fix --list` exist
(`crank_lang/tooling/source_fixes.py`; the rules are in `crank_lang/tooling/fix_rules.py`). `imports` and
`method-calls` run `crank_lang/tooling/fix_imports.py` as before; `method-calls` applies
`imports` first. `visibility` and `sort-imports` are not written yet.
Additions to the design above:

| Rule | Rewrites |
| --- | --- |
| `view-arguments` | Remove a redundant `view(items)` wrapper for a named array passed to a known read-only slice parameter. Preview with `crank fix view-arguments --diff`. |
| `catch-exit` | `A catch \|e\| { fail X }` to `A catch fail X` when `e` is unused; also `return`, `break`, `continue` |
| `field-shorthand` | `Entry { level: level }` or `Entry { level: (level) }` to `Entry { level }` |
| `final-return` | the bare `return` that ends a `E!void` function goes |
| `byte-strings` | `view("INFO")` or `view(("INFO"),)` to `"INFO"` where `[]u8` is expected |
| `repeat` | an array literal of three or more equal literals to `{ repeat v }` |
| `range-loops` | `mut i = a` directly before `while i < b { ... i += 1 }` to `for i in a..b { ... }` |
| `syntax` | all of the above, in this order |
| `type-arguments` | `map.len(i32, m)` to `map.len(m)` where the arguments give the types |
| `closure-types` | `fn [](a: i32) -> bool { ... }` to `fn (a) { ... }` where the callee's function type gives the types |

These rules tie to no warning: what they rewrite stays valid. A spelling that the
language dropped has no rule, as the compiler names the new one. Numbers are
never turned into byte literals, as the tool cannot know that 48 means `'0'`.

**Proof.** The rewritten file is compiled in memory and compared with the
original before anything is written:

- The emitted Direct Wasm must be equal byte for byte, with and without
  inlining: inlining drops the functions that a library never calls.
- The emitted C must be equal as text, after locals are numbered by
  appearance and blocks that only open a scope are dropped.
- Both are compared with checks on. Only the source positions in trap reports
  are left out, since lines move.
- A function without emitted code, such as a generic one the file never
  calls, must have an equal checked tree instead.
- When the whole file does not pass, places are tried in halves, so only
  those that change the code are left out. Each is reported as E816 with the
  reason. A place that the checker rejects under `byte-strings`,
  `type-arguments` or `closure-types` was never a place of that rule and is not reported.

`--check` and `--diff` write nothing and prove every place they show.
Before writing each file, `crank fix` checks its bytes again. If a save changed
them during verification, the tool skips the file and continues with the others.
Rerun the command to verify the new contents. Rewrites keep a consistent
line ending such as CRLF.
The command exits with 0 on success, 1 for pending changes under `--check`
or 2 if a file was refused or a write failed. Places left unchanged (E816)
do not change the exit status.
A module that only compiles when imported, such as `core/io.crk`, is compiled
as an import of an empty program.

Compared: `gofmt` has no style options and `go fix` applies API
migrations as a separate command (https://pkg.go.dev/cmd/gofmt,
https://pkg.go.dev/cmd/fix, unverified); `goimports` edits imports and is a
separate tool (https://pkg.go.dev/golang.org/x/tools/cmd/goimports,
unverified). `zig fmt` has no options and has carried syntax migrations
(https://ziglang.org/documentation/master/, unverified). `rustfmt` is
configurable through `rustfmt.toml` and `cargo fix` applies compiler
suggestions (https://doc.rust-lang.org/cargo/commands/cargo-fix.html,
unverified). Odin ships no official formatter in the compiler (unverified).
`clang-format` is configurable per project
(https://clang.llvm.org/docs/ClangFormat.html, unverified). Crank takes the
Go split and rejects configuration.

## 7. The compiler as a library and the language server (T10)

### `core:crank/*`

Module list as in `docs/reference/collections.md`: `token`,
`lexer`, `ast`, `parser`, later `ir`. Rules added here:

1. Every function that stores results takes the arena that will hold them
   as its first argument. Nothing in `core:crank` uses `IO` or the system
   allocator; reading files is the caller's job. The package builds under
   `freestanding`.
2. Source errors are data. `lexer.tokenize` and `parser.parse_file` return a
   result that contains a diagnostics list (code, span, message, hint, the
   fields of `frontend.Diagnostic`). They fail, through `E!T` and the
   caller's `try`, only when the arena is exhausted or a compiler limit
   (E900) is hit. A syntax error is never a failed `try`.
3. Spans are byte offsets into the caller's source view. Tokens and nodes
   are arena indices, not pointers, which is the handle design
   (`docs/design-order` E240-E249) and the compiler data layout
   (`docs/internals/compiler-data-layout.md`).
4. The token stream is lossless (comments and whitespace are tokens), so
   the self-hosted formatter is a client of `core:crank/lexer` with no
   private lexer.
5. Calls are qualified:

   ```
   import "core:crank/lexer"
   import "core:crank/parser"

   let tokens = try lexer.tokenize(mut arena, source)
   let file = try parser.parse_file(mut arena, source, tokens)
   ```

6. No stability promise before the self-hosted compiler reaches its fixpoint
   stage. The package version is the compiler version.
7. Existing `selfhost/lexer.crk` and `selfhost/parser.crk` are not moved by
   this design; new code is written to the names above so the move is a
   rename.

### `crank lsp`

1. Stage 1 is Python and drives the real checker through one
   `SemanticSession` (`crank_lang/incremental/semantic_session.py:132`) with an overlay of unsaved
   buffers keyed by content hash, as planned in
   section 1 of the first tooling plan. Requests:
   diagnostics, definition, hover, document symbols, formatting.
2. Definition and hover come from an opt-in index sink in the checker. When
   the sink is absent the checker does no extra work, so `crank build` cost
   is unchanged; the exit is an instruction-neutral `profile --compiler` run.
3. The server resolves imports with the same collection table and the same
   lock as `crank build`. A lock mismatch is shown as E802 on the import
   line; the server still analyses the file on disk.
4. Formatting calls `crank fmt`'s function in process. Code actions offer
   `crank fix` rules at a warning's span.
5. Stage 2, after the checker is ported, is the same server built on
   `core:crank`, compiled natively and to Wasm for editors that host Wasm.

Compared: gopls uses the real `go/types` checker and Go ships `go/parser`,
`go/ast`, `go/types` in its standard library (https://pkg.go.dev/go/types,
unverified). Zig ships `std.zig` (tokenizer, `Ast`) and `zig fmt` uses it;
ZLS reimplements analysis (https://github.com/zigtools/zls, unverified). Odin
ships `core:odin/parser` and `core:odin/ast`; OLS builds on them
(https://pkg.odin-lang.org/core/odin/parser/, unverified). rust-analyzer is a
separate frontend from rustc (https://rust-analyzer.github.io/, unverified).
clangd links the Clang libraries (https://clangd.llvm.org/, unverified).
Crank follows Go and Odin: parser in the standard library, one checker.

### Hardening flags

The native and Clang Wasm builds set these explicitly, in debug and release
alike, as one default record, and do not rely on the system Clang defaults:
stack protector, PIE, non-executable stack, full RELRO, and BTI/PAC on arm64.
`build.json` records them. The cost is measured on the paired timing before
the defaults land.

## Compliance order

What a user can show about a build, in this order, each step on the one before:

1. `crank.lock` and the build facts in `build.json`, hardening flags included.
2. An SBOM, plus a report of every `unsafe` and `extern` use across the
   dependency graph, built on `[permissions]`, `allow-unsafe` and E805.
3. Reproducible builds that are checked (`--reproduce-check`, E817).

There are no outside proof files: a proof counts only if the compiler checks
it or a named person reviewed it. Crank makes no claim of meeting procurement,
certification or safety-standard rules.

## Interaction with other designs

| Design | Interaction |
| --- | --- |
| `docs/reference/collections.md` (`feat/collections`) | This design adds tables beside `[collections]` and never changes resolution order. E296 stays the code for a bad collection table; E800 covers the rest of the file. `vendor.toml` keeps its format; the lock adds one digest per binding. The session key gains profile, memory limit and lock digest next to `DependencyManifest.collections`. |
| `docs/design/memory-design.md` (`docs/memory-design`) | Profiles and `--memory-limit` semantics are taken from D4/D5 unchanged; section 4 here only fixes selection order and errors. Tests allocate through explicit authorities, and a test that exhausts a bound fails at its `try` line (D6/D7 one failure rule). `core:crank` takes arenas as arguments (D3). |
| `docs/design/concurrency-design.md` (`docs/concurrency-design`) | The runner starts no tasks inside a test program. A test that uses `task_scope` picks its executor explicitly; with `task.sequential()` the result is deterministic and compared on four backends. Tests with a parallel executor compare outcome and final output only. Parallelism of the test run itself is across processes (`--jobs`), outside the language. |
| Traits (`feat/traits-2`) | Property tests do not need traits: draws are concrete qualified functions. A later `testing.Arbitrary` trait may let `testing.next(T, r)` work for user types; it must specialise statically and stay within the 256-specialisation limit (`SPEC.md:97`). The LSP index sink must record trait method resolution so definition lands on the chosen impl. |
| `docs/design-tooling` | Sections 4 to 6 there (debug info, docs, self-hosting) are unchanged. Its `[dependencies]` table, git revisions and `crank deps lock` are replaced by sections 2 and 3 here. |
| C interop (`SPEC.md:717-740`, D5) | `--foreign-object` (`crank.py:219`) stays for project objects; vendor bindings list their objects in `vendor.toml` and the build passes them through the same staging and digest check (`crank_lang/backends/c/native_build.py:471-489`). |

## Per-backend lowering notes

| Feature | Interpreter | Native C | Clang Wasm | Direct Wasm |
| --- | --- | --- | --- | --- |
| Manifest, lock, collections | resolved in the loader before any backend; identical for all four | same | same | same |
| Lock verification cost in the artifact | none | none | none | none |
| `hosted` | default | default | default | default |
| `bounded` | live-byte counter in the allocation model (docs/design/memory-design.md, to build) | counter in `uni_allocate`, compiled only under `bounded` (to build) | initial pages = maximum pages (exists) | same (exists) |
| `freestanding` | E809 | E809 today (`crank_lang/backends/shared/resource_profile.py:27`) | supported, artifact verified (`crank_lang/backends/shared/resource_profile.py:325`) | supported |
| Unit test entry | call the test function in process, fresh interpreter per test | one `tests` executable per module: `tests --run <index> [--seed S --size N]`, one child process per test so a trap ends only that test; replaces one Python `crank call` process per test (`crank.py:346`) | one module, one fresh instance per test under the existing Node host (`runtime/js/wasm-call.mjs`) | same host, module from the direct emitter; exports `__test_<i>` as today (`crank_lang/backends/direct_wasm/direct_wasm.py:352`) |
| Property test | runner loops over seeds in Python, calling the test with a fresh `Random` | seed and size passed as two `u64` scalars to an exported adapter that builds the `Random` and calls the test; scalar-only exports are kept (`SPEC.md:328`) | same adapter as a Wasm export | same |
| Test trap | `Fault` caught by the runner | non-zero exit or signal of the child | Wasm trap caught by the host | same |
| `using IO` in a test | runner passes an empty reader and a capturing writer (`crank.py:27` `evaluate(..., input_reader=...)`) | child's stdin closed, stdout piped | host `env.write` import captures (`SPEC.md:674`) | same |
| Vendor C binding | SKIP: the interpreter does not call C | linked from the binding's listed `.a` | linked if a wasm32 archive is listed, else E812 | E812: the direct emitter links no C objects |
| Non-test build | test blocks not lowered | no `__test_` symbols | no `__test_` exports | no `__test_` exports |
| Reproducibility | step count | emitted C identical; binary needs `-ffile-prefix-map` | same as native for C; `.wasm` to be measured | `.wasm` identical |
| `core:crank` | runs, slow; used for oracle tests against `frontend.lex` | primary target | builds freestanding | builds freestanding |

## Diagnostic codes

`docs/design/design-order.md` reserves E800-E819 for packages
and tooling. This design uses the block as follows, and the registry on
`docs/design-order` records the same allocation.

E296 (invalid `[collections]` table) belongs to the collections block,
E290-E299, owned by `feat/collections`; this design only refers to it. The
`crank fix` deprecation warnings move out of that block to E806-E808 so the
collections block keeps E296 and leaves E297-E299 free. `feat/collections`
still emits E297-E299 (`crank_lang/frontend/modules.py`, `crank --deprecations`); it renames
them when it adopts this table.

| Code | Meaning | Registry today |
| --- | --- | --- |
| E800 | invalid `crank.toml` outside `[collections]`: unknown table or key, wrong type | free |
| E801 | released: an unknown root is already E291 | was "unknown dependency"; released to the free pool |
| E802 | lock missing, stale, or a file digest differs | allocated, same meaning |
| E803 | released: collection-name conflicts are E293/E296 | was "dependency name collision"; released to the free pool |
| E804 | released: two versions cannot be expressed | was "two versions of a package"; released to the free pool |
| E805 | `unsafe` or `extern` in a pinned root not listed in `allow-unsafe` | allocated, same meaning |
| E806 | retired: a selective import of a bundled module is E203 | free; was E297 on `feat/collections` |
| E807 | retired: `export` on anything but a function or allocator is E002 | free; was E298 on `feat/collections` |
| E808 | retired: `value.method()` is E295 | free; was E299 on `feat/collections` |
| E809 | invalid profile, target name, or profile and backend combination | free |
| E810 | `bounded` without a memory limit; limit without units; `--memory-limit` and `--wasm-memory-pages` disagree | free |
| E811 | `vendor.toml` invalid, a listed file's digest differs, or an unlisted file is read | free |
| E812 | vendor binding has no artifact for this target or backend | free |
| E813 | invalid test declaration: duplicate name in a module, or a parameter list other than one `mut testing.Random` | free |
| E814 | test declares a context the runner cannot grant under the selected profile | free |
| E815 | `core:testing` reachable from a non-test entry point | free |
| E816 | `crank fix` left a site unchanged because the rewrite is not provably meaning-preserving | printed by `crank fix` |
| E817 | `--reproduce-check` found differing artifacts | free |
| E819 | unassigned | free |

## Slice plan

Each slice is one pull request to `dev`, with focused tests and the stated
exit. "Instruction-neutral" means
`python3 tools/bench/bench_changed.py --base origin/dev --candidate HEAD --samples 1 --max-count-increase 1`
reports no increase on the six benchmark programs.

| # | Slice | Depends on | Measurable exit |
| --- | --- | --- | --- |
| T-1 | `crank` launcher; `dev` command group; `--backend all` includes Direct Wasm; `crank env` | none | `crank <c>` and `crank <c>` give identical output for every existing command on `examples/semantics.crk`; `crank test --backend all` prints four backend tags per test |
| T-2 | Baseline measurements this design left unchecked | T-1 | recorded in the PR with commands: (a) are `__test_` symbols present in a `--release` native binary and Direct Wasm module; (b) two Direct Wasm builds from two checkout paths compared with `cmp`; (c) the same for emitted C and the native binary |
| T-3 | Test blocks not lowered outside `crank test`; test body is `E!void`; `using IO` on tests; E813, E814 | T-2 | no `__test_` export in `crank build` output on all three compiled backends; artifact size of `examples/semantics.crk` does not grow; instruction-neutral |
| T-4 | One runner module shared with `tools/checks/fuzz_differential.py`; native `tests` executable; DIVERGED and SKIP reporting | T-3 | a fixture with a deliberately backend-dependent test is reported DIVERGED; wall time of `crank test --backend native` on a 20-test file is lower than today's per-test `crank call`, both measured with the same command |
| T-5 | `core:testing` `Random`, property tests, size halving, `testdata/seeds.toml`, E815 | T-4, `feat/collections` merged | the first 1000 draws for seed 0 are byte-identical on four backends; a seeded failing property reports the same `(seed, size)` on all four; a program not importing `core:testing` is instruction-neutral |
| T-6 | `[build]`, `[target.*]`, `[test]`, `[package]`; E800, E809, E810; session-key fields | `feat/collections`, `feat/memory-limit` merged | rejection fixtures for each code; a build with no manifest performs zero manifest `stat` calls (counted with `strace -c -e trace=newfstatat,openat` filtered on `crank.toml`) |
| T-7 | `crank lock`, verification on read, `--unlocked`, E802, E805 | T-6 | one byte changed in a pinned file gives E802 naming it; compiler phase time for a program with a 50-file pinned root rises by less than the SHA-256 time of those files, measured with `profile --compiler` |
| T-8 | `build.json`, `-ffile-prefix-map`, `--reproduce-check`, E817; CI grep for network modules | T-2 | `--reproduce-check` passes for the six benchmark programs on native, Clang Wasm and Direct Wasm from two checkout paths; instruction-neutral |
| T-9 | `crank fmt` with contracts (a), (b), (c) | none | all three contracts hold for every `.crk` file under `examples/`, `tests/pass/`, `core/`, `selfhost/`; formatting the tree itself waits for a quiet point (docs/design/design-order.md D6.2) |
| T-10 | `crank fix` with rules `imports`, `visibility`, `method-calls`, `sort-imports`; E816 | T-9, `feat/collections` | after each rule, lowered IR of every fixture is unchanged and the matching warning count is zero |
| T-11 | Vendor verification: `vendor.toml` check, E811, E812, SKIP on other backends | T-7, a first real binding | tamper fixture gives E811; the binding's tests pass native and print SKIP elsewhere |
| T-12 | `crank lsp` stage 1 with index sink | T-9 | diagnostics latency on the 10k-line program recorded; build with sink absent is neutral in `profile --compiler` |
| T-13 | `core:crank/token`, `lexer`, `parser` under the collection names | `feat/collections`, memory D3 | token stream equals `frontend.lex` on every fixture; package builds with `--profile freestanding` |

T-1, T-2, T-9 can start now. T-3 and T-9 both edit `crank_lang/frontend/frontend.py` or `crank_lang/ir/ir.py`
paths that the queued branches touch; release them one at a time.

## Open owner questions

Each has a recommendation; the design above already assumes it.

| # | Question | Recommendation |
| --- | --- | --- |
| Q1 | May a project supply its own `vendor:` bindings, or is `vendor:` only what ships with the compiler? | Bundled only, so `vendor:` keeps one resolution place and "audited" keeps one meaning. Project third-party code is a named root pinned by `crank.lock` and gated by `allow-unsafe`. |
| Q2 | Should a `crank fetch` ever exist? | Not now. `origin` in the lock is a note only. Revisit when a second project consumes a shared root; a fetcher would be a separate tool that produces a directory and never runs during a build. |
| Q3 | When does `crank` disappear, and does the `.crk` extension change? | Remove `crank` once the six queued branches merge. Decide the extension separately; if it changes, do it as a `crank fix` rule at the same quiet point as the tree-wide format. |
| Q4 | Is four backends the default for `crank test`? A build is about 0.6 s, mostly Clang (`ROADMAP.md:25`). | Yes; correctness first. `[test] backends` and `--backend interpreter` give a fast edit loop, and CI passes `--require-all-backends`. |
| Q5 | Shrinking by size halving, or integrated shrinking of the draw sequence? | Size halving first: it needs no change to tests or to `Random`, and works identically on four backends. Revisit with data on how large reported failures are. |
| Q6 | SHA-256 or BLAKE3 for the lock? | SHA-256: already used for foreign objects and source snapshots (`crank_lang/backends/c/native_build.py:322`, `crank_lang/backends/c/backend.py:1607`), no new dependency, and hashing is not on a measured hot path. |
| Q7 | Should `crank build --release` refuse `--unlocked` outright? | Warn in this design; make it an error once T-7 has been in use for one release. |
| Q8 | Do E801, E803 and E804 return to the free pool? | Yes; released here and in the `docs/design-order` registry. |
