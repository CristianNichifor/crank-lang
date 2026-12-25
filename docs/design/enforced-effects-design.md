# Enforced permissions (design)

Status: partly built.

- Built: slices 1 to 4 (#178), SPEC.md "Permissions per library", with `crank fix permissions`. They
  meet item F9 of the [checklist](../status/completeness.md).
- Not built: slice 5, the narrow tokens for arguments and environment.

Accepted 2026-12-12 (section 10). Section 1 describes the state before slice 1: line numbers are for
commit 99758001, and "probe" means a small program run on that commit.

**Recommendation.** A function already cannot open a file or read the clock
unless its caller hands it a token. What is missing is a limit for a whole
library: today a "codec" can print or call C and nothing objects. Add one table,
`[permissions]`, to `crank.toml`: one line per library with the things it may
touch. The compiler refuses a program that goes beyond it. The language gets no
new syntax, and a project without the table compiles as before.

This replaces sections 4.2 to 4.5 of docs/design/capability-effects-design.md (the
`effects(...)` clause). Its token, `Path` and `DirectoryAccess` parts stand.

## 1. What exists today

**Already refused.** Each row is a compile error now.

| Attempt | Result | Source |
| --- | --- | --- |
| build a token: `Files { rights: 3 }` | E141 | probe; SPEC.md:1398 |
| call the raw host function: `host_file_open("x", 0)` | E204 | probe; SPEC.md:1200-1203 |
| `time.monotonic()` without the `Host` | E309 | probe; SPEC.md:2444 |
| token in a public export (except a leading `host: Host`) | E143 | SPEC.md:1389 |
| function taking a token used as a plain `fn` value | E710 | probe; SPEC.md:2012 |

So files, streams, arguments, environment and clock are enforced at function
level. Processes, network and random do not exist (docs/status/language-gaps.md:174).

**Not refused.** Each row compiles today.

| Hole | Evidence |
| --- | --- |
| `print` anywhere | by decision, SPEC.md:1419 |
| C through a wrapper: the caller of a safe wrapper sees nothing | SPEC.md:1907-1912; probe: `caller` reports `may_foreign` |
| system memory through `buffer` | probe: `allocation:buffer`; docs/status/completeness.md:35 |
| a token inside a record field: `type Config { files: Files }` | probe: compiles; the parameter reads only `ref Config` |
| a helper that reads the arguments or environment must take the whole `Host`, files included | probe with `os.args`; a clock has its own token, `time.Clock` |

**The report.** `crank effects FILE` prints nine yes/no flags per function
and says it is informational (crank.py:85). It cannot carry enforcement yet:

1. One flag, `may_io`, covers files, streams, arguments and `print`
   (crank_lang/semantics/function_effects.py:19).
2. A clock read sets every flag, as "unknown" (probe). Its name is in the
   observation list (line 21) but not in the known list (lines 37-46).
3. **Cleanup code is missed.** A function that drops a value whose `Cleanup`
   prints is reported without `may_io` (probe). The same gap is a bug in two
   working features: `--threads 4` ran tasks whose `Cleanup` prints on the pool, so
   the output was `3 2 1` and not `1 2 3` (probe, 3 of 3 runs; the pass promises
   "no output", crank_lang/frontend/task_forms.py:751-753), and `--profile freestanding` crashes with
   a Python `KeyError` instead of refusing (probe).
4. An indirect call sets every flag (crank_lang/semantics/function_effects.py:118-120).

**The owner's docs/reference/function-effects.md** (uncommitted, main checkout) is the
tracked file without its last paragraph. This design agrees with it: the flags
stay cautious, prove no purity and refuse nothing. It differs on one point: a
second set of names is added, and that set may refuse a program.

**Precedent.** The freestanding profile refuses `print` and shows the call chain (P001, SPEC.md:1361; probe).

## 2. Options

| | A. Tokens, plus a table in `crank.toml` | B. A clause on functions and types |
| --- | --- | --- |
| Written | one line per library | `fn f() effects(files)` on functions, `fn` types, `extern` and modules |
| New syntax | none | a new clause |
| Who decides | the project that uses the library | the author of the library |
| Existing code | unchanged until the table is added | each `extern`, and each callback type that does more than compute |
| C code | one honest name: `extern` | the author claims what C does; nobody can check it |
| Detail | per library | per function |

Evidence against B:

- If `print` counts, up to 187 of 421 functions in the 67 entry files of
  `examples/` and `applications/` would need a clause or a token: `crank effects`
  says they reach I/O or "unknown" (compiler-made copies included).
- In the earlier design an `extern` without a clause means "everything", so its
  caller must hold tokens. `add` in examples/native-c-interop/main.crk:4 is an
  export and cannot take them (E143). It would compile only with a claim the
  compiler cannot check.

**Recommended: A.** B can be added later for single functions (decision 5). A
third option, a token argument on every `extern`, was rejected: C ignores it.

## 3. The rules

**Rule 1. A function asks for what it touches.** This is today's rule.

```
fn load(files: ref host.DirectoryAccess, space: mut Allocator, at: ref path.Path) -> fs.Error!Buffer(u8) {
    return dir.read_file(files, mut space, at)
}
```

**Rule 2. A project may limit each library, and itself.**

```toml
[collections]
codec = "../codec"
sqlite = "../sqlite"

[permissions]
project = ["files", "output", "extern", "unsafe"]
codec = []
sqlite = ["extern", "unsafe"]
```

`project` is the name the compiler already gives the program's own directory
(crank_lang/frontend/modules.py:165). Its list also covers what it reaches by calling `sqlite`.

| Name | Covers |
| --- | --- |
| `files` | `core:dir` beneath a `DirectoryAccess`, `core:fs` on an open file |
| `anywhere` | `fs.open_path`, `dir.open_path`: any path of the host |
| `input` | standard input |
| `output` | standard output and error, `print` included |
| `args`, `env` | `os.args`, `os.env` |
| `clock` | `time.now`, `time.cancel_after` |
| `threads` | `task.parallel(host)` |
| `extern` | any call into C |
| `unsafe` | any `unsafe` block |

The implemented permission list in SPEC.md also includes `process`,
`network` for a preconnected stream, `listen` for a listener that the launcher
bound, and `random` for host entropy.

**Rule 3. With the table, every library is limited.** A missing line is an empty
list. Without the table nothing is limited. `base:` and `core:` take no line:
what they do counts for the code that calls them.

**Rule 4. Naming is using.** A library uses everything its code can reach
through the functions it names, whether it calls one, spawns it as a task,
passes it as a value or writes it as a closure.

**Rule 5. A callback counts for whoever supplied it**, not for the code that
calls it through a parameter:

```
// codec.each takes step: ref fn(u8) -> i32 and calls it. Its list [] is enough.
// project needs "output", because the closure is written here.
fn total(data: []u8) -> i32 {
    return codec.each(data, fn [](b: u8) -> i32 {
        print(b)
        return b as i32
    })
}
```

So each function is charged to its own library and to everyone who names it.

### How each case follows from the rules

| Case | Result |
| --- | --- |
| `ref fn` closure | charged where written. It already becomes direct calls (SPEC.md:2039) |
| plain `fn` value | charged where the function is named; calling the value adds nothing |
| `own fn` returned by a library | the library, and whoever names the function that made it |
| trait call | concrete type: a direct call (SPEC.md:2494). Type parameter: charged to the code that chose the type |
| generic code | checked per use, after the types are known; unused generics are not checked |
| `Cleanup` | counts where a value of that type is cleaned up; for a type parameter, the code that chose the type. It takes no token (docs/design/cleanup-design.md:223-224) |
| tasks | a spawn is a call; the same with and without `--threads` |
| C callback | code passed to C counts where it is named |
| token in a record | the file call still counts, whatever the signature looks like |
| standard library | one fixed table maps each host function to one name; a test fails if a host function has none |
| tests | `crank test` does not limit `project`; libraries stay limited |

Only code reachable from `main`, an export or a test is checked; a branch that
never runs still counts. Of nested directories, the innermost owns the file.

### Error messages

```
codec/codec.crk:3:45: error[E410]: codec uses extern, which its permissions do not allow
  call chain: codec.decode -> c_work
  help: codec = [] is set in crank.toml. Add "extern" there, or remove the call
```

The chain is built as for P001 (crank_lang/backends/shared/resource_profile.py:122-130). E414 is a bad
table: an unknown permission or library, a duplicate or a wrong type.

## 4. What stays refused

- Everything in the first table of section 1, with the same codes.
- A library that grants itself permissions: only the nearest `crank.toml` above
  the entry file is read, as for collections (crank_lang/frontend/modules.py:204-230).
- A list for `base:` or `core:`; claims such as "this C only reads files".

## 5. What cannot be promised

- **`extern`**: C can do anything, even at load time without a call
  (docs/reference/c-interop.md:172-175). The list says C is used, never what it does.
- **`unsafe`**: a wrong pointer can break any rule, this one included. The
  strong promise holds only when no list contains `extern` or `unsafe`.
- **Which file**: `files` is yes or no; the `DirectoryAccess` a library gets limits where.
- **Resources and secrets**: a library with `[]` can still loop forever, trap,
  use memory or return a secret. Bugs in the compiler or `core:` stay bugs.

## 6. The four backends

The check runs once, on the checked program, before any backend. The interpreter,
native, Clang Wasm and Direct Wasm get the same error text, and an accepted
program gives the same output bytes as without the table. There is no run-time
check. On both Wasm backends file imports appear only when reached
(SPEC.md:1309-1311), so "no `files`" can be confirmed from the import list.
`extern` exists only on native (E212, probe).

One cost in the tool: today `crank.toml` is read only when an import names a
library (docs/reference/collections.md:114-116). Because `project` can be limited too,
`build`, `run`, `check` and `test` must look for it every time.

## 7. Other languages

From general knowledge, not checked. **Zig** passes allocators, and lately I/O,
as arguments (rule 1), but a library can still call the system directly: hence
rule 2. **Rust** can forbid `unsafe` per crate, but any crate may open files.
**Go** and **Odin** let any package do anything. **Deno** gives permissions to the
whole program, so every dependency shares them: hence one line per library.

## 8. Migration

No source file changes. `crank fix permissions` adds the table with what each
library reaches today; the owner then deletes what should not be there. It never
edits an existing table.

## 9. Slices in build order

| # | Content | Accepted when | Size (**estimate**, with tests) |
| --- | --- | --- | --- |
| 1 | Fix the three `Cleanup` gaps and the clock entry | `effects` shows `may_io` for a printing `Cleanup`; `--threads 4` prints in sequential order; freestanding gives P001; a clock read is not "unknown" | 150-250 lines, 1-2 PRs |
| 2 | Report names and chains per library in `crank effects`, version 2; mark calls made through a parameter | golden reports for closure, `fn`, `own fn`, trait, `Cleanup`, task and C; version 1 flags unchanged; every host function has a name | 300-450 lines, 1 PR |
| 3 | The table, E410, E414, cache key, SPEC.md | one reject fixture per name and per row of section 3; same message on four backends; output bytes equal with and without the table; editing the table invalidates a warm session | 300-400 lines, 1 PR |
| 4 | `crank fix permissions` | table written for both applications; a second run changes nothing; the result compiles | 100-200 lines, 1 PR |
| 5 | Narrow tokens `host.args`, `host.env` | a helper reads the environment without holding `Files`; old calls still compile | 150-300 lines, 1 PR |

Slice 1 fixes bugs, so it is worth doing whatever is decided. F9 is met after 3.

## 10. Decisions (2026-12-12)

The owner accepted the recommended answer to each question.

1. **The limit is a table in `crank.toml`**, not a clause in the source. It
   needs no new syntax and the user of a library decides.
2. **`print` counts**, as `output`, only where a table exists. It still needs
   no token. An exception would be a hidden rule.
3. **A library without a line is refused everything.** A new dependency then
   starts with nothing, and the error names the line to add.
4. **Memory is not a permission yet.** Every builtin and library function that
   allocates names its allocator (F6), so `memory` can mean "calls
   `system_allocator()`" when it is added.
5. **There is no limit on one function**, such as "never prints", until a real
   program needs it; moving the code into its own library works.
6. **The planned `allow-unsafe` key is dropped**
   (docs/design/tooling-design.md:134, not built): the table says the same in
   one place.
