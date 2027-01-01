# Module interfaces: check a module against its imports' interfaces (design)

Status: partly built.

- Built: slices A, B, C and E, and most of D: `crank check --cache on`
  ([module_cache.py](../../crank_lang/incremental/module_cache.py)), `crank api`
  ([guide](../guides/module-api.md)), `crank check --watch` (#324) and the language server (#327)
  use it. Lowered modules (F, #322) and C per module (G, #323) exist, are off by default and serve
  no command.
- Not built: the rest of D: programs with C declarations or `own fn` are checked whole. The cache is
  off by default.

Written 2026-12-13. The direction is approved (language direction plan, item 8); section 11 records
the open questions. Line numbers and measurements are for commit 624983f1.

**Recommendation.** Write one interface per module: the checked declarations plus the
facts the compiler infers from bodies. A module is checked and compiled from its own
source and the interfaces of its imports, never from their source. Reuse is decided
by content hashes only. One repeated scan in the C emitter, half of the edit loop on
the measured project, is already fixed (slice A).

## 1. What an edit costs today

**Project.** `generate_workload` of tools/bench/benchmark_scalability.py: 9,968 lines,
40 worker modules, one generic module, one main module. Every worker imports only the
generic module; main imports all workers. It is arithmetic: no owners, views or closures.

**Command line.** `crank build main.crk --target native --native-artifact exe` (debug), one
run per row, in order, same output directory. Instructions are user-space and include
Python, Clang and the linker. Wall times are from a loaded laptop (load 17 to 27): read
them as shares, not as speeds.

| Step | Instructions | Wall | Modules parsed | Bodies checked | Objects compiled |
| --- | ---: | ---: | ---: | --- | ---: |
| cold | 50.6 G | 23.2 s | 42 | all | 44 of 44 |
| nothing changed | 29.8 G | 8.6 s | 42 | all | 0 |
| one line in one body | 30.4 G | 8.8 s | 42 | all | 1 |
| one exported signature and its caller | 30.6 G | 9.0 s | 42 | all | 2 |

Only Clang work is saved. Phase times of the one-line edit, in ms:

| Emission | Lowering and its analyses | Native objects and link | Parse and resolution | First check | Process and unattributed |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 5,637 | 990 | 421 | 454 | 235 | 660 |

**One persistent session** (`CEmissionSession`, whole-bundle reuse off), same project, C emission only:

| Step | CPU | Bodies rechecked / skipped | C bodies reused / emitted |
| --- | ---: | --- | --- |
| cold | 8.8 s | 42 / 0 | 0 / 40 |
| nothing changed | 5.8 s | 1 / 41 | 40 / 0 |
| one body | 5.9 s | 2 / 40 | 39 / 1 |
| one signature | 5.5 s | 3 / 39 | 39 / 1 |

With 39 of 40 bodies reused, the session still spends 3.6 s in emission. The cause is not
the bodies:

| Finding | Evidence |
| --- | --- |
| `CBackend.generate` scanned each body again for every other module (before slice A) | 1,771 scans for 41 modules; 2.7 s of 6.7 s under cProfile |
| One scan per body removes it | shipped in slice A, nothing edited: **29.2 G to 14.2 G instructions**; `module.c` and every native unit are byte-identical |
| Smaller gain on the 1,150-line edit-reuse workload, which uses more of core | 8.31 G to 6.05 G |

The cost grows with modules times bodies, so 400 modules would be worse (inferred, not measured).

## 2. What exists and what happens to it

| Cache | Where | Reuses today | Used by | Fate |
| --- | --- | --- | --- | --- |
| `ParseCache` | memory | unchanged parse trees, by path and text hash | language server | keep |
| `SemanticSession` | memory | whole checked program, when no input changed | tests, benchmarks | replaced by the module store |
| `FunctionReuseSession` | memory | bodies of functions that take and return scalars, with restrictions | tests, benchmarks | replaced after slice F; its dependency extraction (checked_dependencies.py) is reused |
| `CEmissionSession` | memory | C text of those functions; whole bundle | tests, benchmarks | replaced after slice G |
| `module_identities`, `stable_identities` | memory | declaration names independent of traversal order | the sessions | keep: they become the names in the interface |
| `.native-cache/` objects, ThinLTO cache | disk | Clang output, by C text, flags and tools | every native build | keep unchanged, below the new store |

The command line has no cache above Clang. The sessions need a process that stays alive and
validate the whole source closure. They show that replay can be exact; they are not a base to grow.

## 3. The interface of a module

Two forms of the same data: a canonical file for the compiler, and the text of
`crank api` for people (section 8). "Private" means reachable only through an exported item.

| Part | Content | From |
| --- | --- | --- |
| Header | format version, module name, compiler identity | - |
| Exports | names, kind, package-only flag (`export(core)`), deprecation | declared |
| Types | fields with types, enum variants, `distinct` base, C layout; also private types used by an export | declared |
| Type facts | owns storage, must be consumed, has `Cleanup`, size and alignment, holds a view, Id or `own fn` | declared, closed over fields |
| Functions | parameters with mode, `comptime` parameters, `where`, result, error set, `using`, symbol | declared |
| Generics | body tree, plus signature, facts and symbol of every private item it names | declared |
| Constants, aliases | folded values, not expressions | computed |
| Traits and implementations | methods, requirements, the implementing type | declared |
| Foreign items | C symbol, types, `unsafe` and callback flags | declared |
| View origins | which parameters a returned view may come from | **inferred**, origins.py |
| Stores | which parameter keeps an owner, view or allocator of another; releases, restricted, deferred | **inferred**, `Summary` in arena_provenance.py:156 |
| Id brands | required slab per Id parameter, brands of results, slabs cleared | **inferred**, `Brands` in origins.py |
| Effects | allocation sources, may trap, may diverge, I/O, unknown | **inferred**, function_effects.py |
| Host uses | names used (files, clock, extern, ...) and the calls that lead there; uses through a function argument kept apart | **inferred**, host_uses.py |
| `Cleanup` facts | effects and host uses of destroying each exported type | **inferred**, drop_calls.py |
| Task facts | safe on the pool; static cost, capped at the submit limit | **inferred**, task_forms.py |
| Integer facts | predicate bodies that are one comparison (loop_accumulators.py reads them across calls) | **inferred** |
| Emission facts | grows storage (kept out of line); small leaf that may be inlined, with its C text | **inferred**, backend.py |

**Left out.** The library that owns the module for `[permissions]`: it depends on the entry's
crank.toml, so the program step joins owners with host uses. The number of callers: it depends
on the importers. Comments and positions: a moved line must not change the hash; positions live
in a side file for messages. A fact that cannot be computed is written as *unknown*, which
importers read as the worst case. It is never omitted.

## 4. Inferred facts and the hash

A body edit can change an interface without changing one declared character.

| Edit | Declared part | Inferred part | Importers |
| --- | --- | --- | --- |
| another constant in a body | same | same | not checked |
| body now returns a view of `b`, not `a` | same | origins | users of that function, may fail |
| body now keeps a borrowed allocator | same | stores | users of that function, may fail |
| body now calls `print` | same | effects, host uses | users, then the permissions step |
| body grows from 40 to 60 nodes | same | task cost | only modules that `spawn` it |
| generic body edited | changed | - | modules that instantiate it |
| field added to an exported type | changed | layout | users of the type |

Rules:

1. One hash per **item and fact group**: `declared`, `borrow` (origins, stores, brands),
   `effects` (effects, host uses, `Cleanup`), `task`, `emit`. The module hash covers all of them.
2. An importer records each pair it asked for, such as `(map.get, borrow)`, with the hash it saw.
   It is stale when one recorded hash differs, so a cost change does not touch a module
   that never spawns.
3. After a recheck, an interface with equal hashes stops the work there.
4. Asking for a name that does not exist is recorded too. Adding that name later
   makes the importer stale.
5. Facts are stored in a canonical order and by stable name, never by object number.

Imports cannot form a cycle (E201), so modules are processed in dependency order and each
fixed point (origins, stores, brands) stays inside one module, on finished facts from outside.

An error caused by an inferred change says so in a note: "`first` now returns a view of `b`, before of `a`".

## 5. Files and keys

`.crank-cache/` beside the output, one set of files per module and key:

| File | Holds | Read by |
| --- | --- | --- |
| `NAME.iface` | section 3 | importers |
| `NAME.body` | checked and lowered functions, warnings | emitters, interpreter |
| `NAME.c` | C text per function, helpers and types used | the final native step |
| `NAME.deps` | the key below and the recorded pairs | the driver |

| Key part | Why |
| --- | --- |
| source bytes | the module itself |
| each import as written, its resolved path, and the candidate files that were absent | a new local file can shadow a library |
| recorded `(item, fact group)` hashes | section 4 |
| compiler identity: all compiler sources, runtime headers, Python version | a new compiler must not read old results |
| options that change checking or emission: profile, tests, `--no-trap`, threads, memory limit | today only some are in a key |
| content hash of the file itself | a damaged file is a miss |

Plain data only (canonical JSON), never `pickle`: a cache file must not run code. Files are
written under a temporary name, then renamed. Deleting the directory is always safe.

## 6. Correctness

**Rule.** A build with a cache gives the same bytes and the same diagnostics as a build without it.

| Guard | What it prevents |
| --- | --- |
| The checker of a module receives interface objects, not trees of other modules | reading something that is not in the interface: there is nothing to read |
| Every question to an interface goes through one function that records it | a forgotten dependency |
| Keys hold content, never times or sizes | a stale file with a fresh date |
| A failed module writes nothing | an error hidden by an older success |
| `--cache verify` recomputes every hit and compares; a difference is a compiler error naming the module and the fact | a wrong key that the first guards missed |

This makes a wrong reuse impossible only as far as the recording is complete, so it is also tested:

| Test | Method |
| --- | --- |
| Random edit sequences | fixed seeds; 5 to 12 modules built from templates with views, owners, allocators, `Cleanup`, generics, spawns and host calls. Steps: edit body, change origin, add a store, add a field, rename, add or remove an import, add a shadowing file, break and repair, revert. After each step compare the cached build with a clean one: diagnostics, interfaces, C, Direct Wasm |
| One edit per fact | for every row of section 3, an edit that changes only that fact. An importer that uses it must be rechecked; one that does not must be skipped |
| Removed-guard test | drop one fact group from the hash; the random test must fail. This shows that the test can find the fault |
| Damage | cut, altered and swapped cache files, two builds at once: a miss, never a wrong result |
| Whole corpus | tests/pass and tests/reject: module by module equals whole program; one CI job per batch with `--cache verify` |

## 7. Passes that need the whole program

| Pass | Why it is global | Decision |
| --- | --- | --- |
| Names `m3__push`, numbered in traversal order (modules.py:655) | one new import renames later modules | **done** in slice B: the emitted C is named after the module path |
| Generic instances | created by importers, grouped in the file that defines the generic | store each by generic hash and arguments; the program step emits each once |
| Chains of copies without end (E183) | a chain may cross modules | the step that creates the instances keeps which copy asked for which; same error |
| Call counts for single-call inlining (backend.py:464) | depends on every caller | modules store call edges; the program step decides and only adds the `UNI_SINGLE_CALL` mark. Function text is stored without it |
| Shared or static linkage, inline leaves (backend.py:2640 to 2710) | depends on references from other modules | modules store reference sets; the program step decides |
| Spawn batches and costs | read callee bodies through all calls | the facts `task safe` and `cost`; the batch is local to its function |
| `own fn` calls: which closures reach a call (closures_escaping.py) | flow through the program | stays global. A program that uses `own fn` lowers the affected modules together, reported as a miss |
| Effects, host uses, permissions | through all calls; owners come from the entry | facts per module; the program step checks permissions |
| Recursion without end (E712) | call cycle | stays in a module; instances that call back are checked in the program step |
| C symbol conflicts (E210), exports, `main`, tests | program facts | program step |
| C type names, helpers, constant tables | collected in global order | **done** in slice B: named by content, and each C unit holds the ones it uses |
| Direct Wasm indexes and its inliner | global numbering | bodies stored with symbolic references; numbering and inlining stay in the program step |
| One C unit for `--release` without `ld.lld` | Clang sees all | unchanged: same text, put together from stored parts |

Run-time speed is protected by this rule: no instruction count in the programs gate may rise in any slice.

## 8. `crank api`

`crank api core/map.crk` prints the interface as text: declarations in source order, and inferred
facts as comments, because they are promises the author did not write. Example (proposed output):

```
pub fn first(a: []u8, b: []u8) -> []u8
    // result: view of a
pub fn add(list: mut List(Text), item: Text) -> mem.Error!void
    // list keeps: item
    // uses: memory of list
```

Options: `--declared` leaves out the facts, `--json` prints the canonical form, and
`--check FILE` exits 1 with a diff when the interface differs from a committed copy.

## 9. Slices, in build order

Sizes are estimates in lines of Python, without tests.

| # | Slice | Acceptance | Size |
| --- | --- | --- | ---: |
| A (shipped) | Scan each emitted body once | one scan per text (counted); C byte-identical on the corpus; the table of section 1 measured again | 5 to 20 |
| B (done) | Names from module paths, and the common C header split per unit (below) | a new import in main compiles only main's C unit and the new module; counts in the programs gate do not rise. All emitted C changes once | 150 to 250 |
| C | Interface writer and `crank api`, no reuse | golden text for five core modules; the one-edit-per-fact tests on hashes; hash stable under reordering and comments. Report how often past commits to core/ changed inferred facts | 500 to 700 |
| D (first part done) | Check a module against interfaces, in one process | same diagnostics as today on tests/pass and tests/reject; the checker cannot reach a foreign tree | 900 to 1,300 |
| E (done) | Store on disk for `crank check` | body edit in the 42-module project: 1 module parsed and checked; signature edit: 2; random edit test; `--cache verify` | 300 to 450 |
| F | Lowering and analyses per module, instances stored | same IR as a clean build; body edit lowers 1 module | 800 to 1,200 |
| G | C per module, program step | same C as a clean build; body edit emits 1 module; remove the three sessions | 500 to 700 |
| H | Direct Wasm bodies; language server on the store | same Wasm; an edit in the editor checks one module and stale users | 400 to 600 |

**What slice B found.** Stable names alone saved nothing. The key of every object holds the
text of the common C header, and that text held the types, constant tables, helpers and
inline functions of the whole program, so one new record in main still compiled every unit.
The header is now the C runtime only; a unit holds the definitions it uses, in an order that
follows from their needs. Types are already named by content here, not in slice G. The
checker's names are still numbers: only the C emitter translates them, so slice D must
still give a module names that do not depend on the program.

Still whole-program after slice B: a change of what the program asks of the runtime (arenas,
files, folders, float printing, C imports, threads, a memory limit) changes the header and
compiles every unit again. Such an edit is rare, so the runtime is not split.

Cold debug build, user-space instructions, one job (`UNI_NATIVE_JOBS=1`), each figure from
two or more runs. "Before" has the stable names and the old header.

| Project | | Before | After |
| --- | --- | ---: | ---: |
| 42 modules of section 1 | whole build | 32.91 G | 32.92 G |
| | Clang, all 44 units | 18.385 G | 18.387 G |
| | text Clang parses after preprocessing | 13.990 MB | 13.989 MB |
| applications/config_check | whole build | 11.37 G | 10.75 G |
| | Clang, all 13 units | 5.82 G | 5.19 G |
| | text Clang parses after preprocessing | 5.71 MB | 4.49 MB |

No unit parses more text than before. The names alone cost Clang 0.03 % on the 42 modules.

**What slice C found.** `crank api` writes the interface. The plan changed in these points:

- The compiler identity is only in the cache key (section 5). In the interface it would
  change every saved copy with every compiler.
- A function that meets an `own fn` value has no facts: which closures it can be follows from
  the whole program. All its groups are *unknown*, like those of a C function.
- The calls that lead to a host use are not in the interface. They name private functions, so
  a rename would change a hash. Like positions, they belong in the side file for messages.
- The body of an inline leaf is stored as the parsed tree, not as C text. The text follows from
  it, and exists only after emission. Every `core:` function that calls no other has it,
  without the limit on C lines, which is known only then.
- A generic function, and a default method, has no facts. Importers have the body and
  infer the facts for their own type arguments.
- No fact depends on the order of declarations. The slice found one that did: when a function
  stood before the one whose view it returns through a local, origins.py kept "temporary"
  beside the right origin, and refused some programs (E171). Each group of functions that
  call each other now grows its origins from "nothing known".

How often an edit changes a fact but no declaration, over the past commits to `core/` and
`base/`. Old sources were read by the compiler of this slice, after replacing four old
spellings. Squash commits are left out, because their parts are counted.

| | |
| --- | ---: |
| commits, newest first, back to the rename to `.crk` | 39 |
| commits with a module that this compiler still accepts before and after | 14 |
| edited modules compared / not accepted | 38 / 120 |
| same interface after the edit | 19 |
| a declaration or a generic body changed, no fact | 17 |
| a fact changed under an unchanged declaration | 2 (`map`, `set`), in 2 commits |
| modules not edited, whose facts changed through an import | 1 of 594 |

The sample is small and recent: the language changed too much to read more. Most of
`core:` is generic, so its edits count as changed bodies.

**What slice D has so far.** `crank_lang/incremental/module_store.py` checks one module at a time
in one process. Slice E puts it on disk and behind `crank check`.

- A unit is the module's own tree and the declarations it can reach in the interfaces of its
  imports. A function of another module has no body there, only facts: `ProgramIR.imported`.
- The store answers only "no fault", with the warnings of each module. After any fault it runs the
  ordinary check, so the message of a fault never comes from the new path. The tests compare the
  first fault all the same. In `crank check --watch` and the language server the store also gives the
  diagnostics of one faulty module, while its last sound form stands in for its importers
  (`module_faults.py`). Two faulty modules, a changed interface and messages that depend on the whole
  program still go to the ordinary check.
- The language server keeps what each module resolves (`tooling/lsp_index.py`) and makes that of the edited
  module again; places in the edited file move with their declaration. Where an answer does not follow from
  that, as for copies on which modules differ, effects and renames, the ordinary check of the program gives it.
  The ordinary check also runs after a save, to find a wrong store.
- A module keeps its number for the life of the store.
- A module with a file per target is checked whole: its files are compared with each other, and
  `crank check` checks such a program for each target.
- A module makes its digests only when a module that it used has been checked again. The first check
  therefore makes none. It took 5% more instructions than the ordinary check for `log_summary` (22
  modules) and for the generated program of 42 modules; with eager digests and second runs of the
  analyses it was 46% and 49%.
- An edit that makes nearly all modules stale is checked by module too: for a generic body that 40
  modules copy it took 5% more than the ordinary check, which would leave no module for the next edit.
- A unit has only the facts that the check reads. The effects and the C facts that emitters need are
  left for slice F.
- Two facts were missing in slice C: whether a key policy may call a function (E185), and the
  body of a function that returns `mut`, which every caller expands in place.
- A `[permissions]` table is about the whole program. Each module keeps who calls what and which uses
  its functions answer for; one step joins them with the owners of the files. After a refusal, the
  ordinary check writes the message with its call chain.
- A function with `spawn` is checked like any other, with one exception. A task holds the arenas behind its
  arguments, and an arena can come from a caller in another module. When a module has such a function
  and any module of the program makes an arena, the program is checked whole. So is one under a
  `[permissions]` table in which one module has `time.cancel_after` and another `task.check`, which then
  reads the clock.
- These programs are still checked whole: C declarations and `own fn`. They are the rest of slice D.

The [editor restart proposal](../internals/editor-restart.md) describes
which navigation data a future language server trial would need alongside
these interfaces and how to measure the cost of restoring both.

**What slice E found.** `crank check --cache on` keeps the checked modules of a program in
`.crank-cache/` beside its entry file (`crank_lang/incremental/module_cache.py`).

- One option is the only switch. `off` is the default and the ordinary check. `on` uses the files.
  `verify` does both and fails if the answers differ, or if a stored fact is not the one that a
  fresh check finds; it names the module and the fact group.
- There is one folder for each entry file, not one set of files for each module and key. The numbers
  of modules belong to the folder, so the files need no stable names. Two programs share nothing.
- Each module is one JSON file named by the digest of its content, and `index.json` starts with its
  seal: an HMAC-SHA-256 of the rest under a secret of the user. A file that is missing, cut, altered,
  written by another compiler or sealed with another key is a miss, and everything is checked again.
  Files are read in parts, only when a check asks for them.
- The secret is 32 random bytes in `${XDG_CACHE_HOME:-~/.cache}/crank/cache-key`, made with mode 0600
  on first use and never inside a project. A `.crank-cache/` that came with a project (a clone, an
  archive, another user) can therefore not make `--cache on` accept a program that the ordinary check
  rejects: nobody else can seal an index. The index names each module file by its digest, so its seal
  covers them. Without a readable key the cache is neither read nor written. Deleting the key only
  makes every cache a miss once. This does not protect against a process that already runs as the user.
- Nothing is stored for a program with a fault or one that is checked whole, so these cost a little more
  than without the cache.
- With `--explain-generics` or `--target` the option has no effect.
- With `--json`, `on` gives the object of the ordinary check, except that `functions` is always `null`.
  Those names are numbered across the whole program (`m29__sift_down__closure12`), so a check of the
  edited modules cannot give them. It is `null` for a fault and for a program checked whole too, so
  the shape does not depend on what the cache held.

In the generated program of 42 modules a body edit parses and checks 1 module, and an edit of a
signature and its caller 2.

User instructions of the command, in millions, with the bytecode of the compiler already cached
(measured on `feat/check-cache` before the port to dev, not measured again):

| Check | `log_summary`, 22 modules | generated program, 42 modules |
| --- | ---: | ---: |
| `--cache off` | 4,050 | 7,570 |
| `on`, first check | 4,460 | 8,065 |
| `on`, nothing changed | 467 | 504 |
| `on`, body edit in the main file | 1,890 | 606 |
| `on`, body edit in one import | 600 | 705 |
| `on`, edit of a generic body that 40 modules copy | | 7,988 |

Each slice lands alone. D is the risky one: if it cannot match today's diagnostics, stop after C.

## 10. The first visible gain

**Slice A** has shipped alone: it removed half of the instructions of an unchanged build on the measured project. `tests/test_unit_references.py` counts the scans.

The first gain from interfaces themselves is **slice E**, for `crank check`. For a build it is bounded by
parse, resolution and first check: 0.7 s of the 8.8 s edit build. Builds gain in F and G.

A limit: unattributed work, native dependencies and link took about 0.9 s here. The target "under 0.2 s at
50,000 lines" therefore also needs a resident process or the self-hosted compiler.

## 11. Questions for the owner

| # | Question | Recommended answer |
| --- | --- | --- |
| Q1 | Land slice A now, apart from this plan? | Done. Small, measured, output unchanged |
| Q2 | May an inferred fact change break an importer without a warning at the function itself? | Yes inside a project, with the note of section 4. Libraries guard themselves with `crank api --check`. Written origins stay a later option |
| Q3 | May slice B change every emitted C name once? | Yes, as one commit with instruction counts. Exported symbols do not change |
| Q4 | Keep the in-memory sessions after slice G? | No. Two reuse systems double the risk; remove them when the store passes their tests |
| Q5 | Is the cache on by default? | For `crank check` after E, when the random test and `--cache verify` have passed in CI for two batches. Until then the default is `--cache off`, which stays afterwards |
