# Incremental native object builds

Debug and LTO native builds compile one C translation unit per source module to
a real object with `clang -c`. They also compile a runtime-state unit and, when needed, an entry
unit. The same PIC objects link into `program` and `module.so`. The public scalar
ABI and artifact selection options are unchanged. `module.c` remains the complete,
inspectable monolithic source used by the Clang Wasm backend and profiling tools.

The cache lives in the selected output directory at `.native-cache/`. Repeating a
build with the same output directory after an edit reuses matching objects. It
still parses, checks, lowers and emits the complete source program, resolves
system includes, validates cache contents and links the requested binaries whose
inputs changed. This is native object reuse, not incremental frontend checking or incremental linking.

## Reusing a staged Linux link

A watched build stages a new program or shared library before it replaces the
previous one. Without LTO, the linker can be skipped when a save changes the
source but leaves every generated object and link input unchanged. The key
uses the final names of generated objects and the output, so a fresh staging
directory does not invalidate it. It keeps object order, the digest of each
validated or newly compiled object, tool identities, flags and the link
environment. The object builder passes its command, digests and reuse count
directly to the rest of the build. The next build validates its inputs again.

A hit requires a recognized Linux Clang trace, a valid link receipt and
unchanged linker inputs. Staged links bypass reuse for script tools, compiler
configuration files, explicit linker scripts and unrecognized traces. The key
includes the digest of the linker selected in the trace. The build copies the
previous image into staging and checks its bytes and mode before accepting
the copy. A damaged image, missing
receipt, changed library or changed object triggers a new link. Explicit
foreign objects, bitcode and link libraries still require linking. Source
checks, build facts and publication still run on a hit. A failed link leaves
the previous program in place.

## Builds with nothing to do

With `--cache on`, on Linux, a successful `crank build` leaves `.crank-build.json` in its output
directory: the inputs it read and the files it wrote. When all of them are as
they were, the same command prints the same warnings and paths and stops before
the compiler starts. `--cache off`, the default, always builds. `--cache verify` removes
everything in the output's `.native-cache/`, uses no shared object, builds, and fails if a build
that would have been skipped now fails, warns or writes something else. No other
build may use the output directory at that time.

A skipped build does not touch its outputs, so their times stay. After a source
was only touched, `make` therefore runs the rule again each time; let the rule
`touch` its target when that matters.

- Read again and compared by SHA-256: each source, `crank.toml`, `crank.lock`,
  each name that was looked up and not found, and each output file.
- Compared exactly: the options, the file that the source path leads to through
  links, the working and output directories, the umask, the
  environment (without `_`, `SHLVL`, `OLDPWD`, `COLUMNS` and `LINES`), the
  Python version, which programs `PATH` gives and the files behind them, and what
  `clang -###` answers.
- Compared by file identity, size, mode and times, not by content: the files of
  the compiler and its runtime, Clang, the linker and their libraries, C headers,
  the directories searched for them, the names that `__has_include` tests, and what
  the linker read.

A build leaves no receipt when another build used the directory at the same
time, when its working directory is gone, when the linker reads options from a
file or cannot list its inputs, when a header tests `__has_include` with a macro, when a tool or compiler file
changed during the build or in the two
seconds before it, with `--release --unlocked`, `--target-cpu native`, foreign
objects, headers, bitcode or libraries, `--check-items`, `--reproduce-check`,
`--verify-ir`, `--reuse-direct` or `--wasm-memory-pages`, and while the compiler
is profiled. Other systems always build.

## Sharing objects across output directories

Set `CRANK_NATIVE_OBJECT_CACHE` to an absolute path in a private, trusted
directory to reuse matching objects across local output directories. Leave
it unset for the usual per-output cache. The shared directory must be owned
by the current user and deny group and other writes. Protect its parent
directories too. A digest detects accidental damage. Anyone who controls
the cache can replace an object and its receipt.

The shared path supports ELF hosts with a recognized Clang driver, identifiable
libraries and reproducible includes. Unsupported configurations fall back to
the per-output path. A shared hit copies the object into the build and still
links the requested artifacts. The build report records `shared_cache` and
marks individual shared hits with `"shared": true`. The cache trims old
entries after insertion with a 1 GiB target.

## Unit rule

One rule decides how native code is split, by build mode:

| build                    | units                        | cross-module inlining |
|--------------------------|------------------------------|-----------------------|
| `--release` (`--native-lto auto`), `ld.lld` on PATH | per-module objects, cached ThinLTO backends | the ThinLTO link |
| `--release` (`auto`) without `ld.lld`, or `--native-lto none` | one unit: the whole `module.c` | Clang, within the unit |
| `--release --native-lto thin` | per-module objects, cached ThinLTO backends | the ThinLTO link |
| `--release --native-lto full` | per-module objects           | the full LTO link     |
| debug (`-O0`)            | per-module objects           | none (`-O0` inlines nothing) |

Clang inlines only within a unit, so per-module release objects left every call
into another module (core.map increment, core.text hashing, code point cursor
methods, digit kernels) a real call. A release build therefore compiles the
complete program once; it gives up object reuse, which matters for edit-build
loops that use debug builds. There is no header-inline rule: copying small
cross-unit functions into the shared header as `static inline` helps only
optimizing per-module builds, which no longer exist without LTO, and `-O0`
does not inline them. Functions that grow a buffer (they call `buffer.grow`)
are `noinline` so an inlined slow path does not push its caller's hit path
over Clang's inline budget.

Measured against both header-inline alternatives (user-space instructions,
`crank build FILE --target native --release --native-artifact exe`, then
`python3 crank_lang/tooling/native_instruction_profile.py --json PROGRAM`):

| program                       | per-module | leaves <= 200 lines | closures <= 256 lines | one unit |
|-------------------------------|-----------:|--------------------:|----------------------:|---------:|
| code point for-in, 1e6 rounds | 2,900,242,646 | 1,254,242,571 | 1,196,242,595 | 1,162,241,458 |
| code point hand loop          | 1,257,242,614 | 1,200,242,569 | 1,200,242,606 | 1,170,241,461 |
| fmt-ints, 100000 rounds       | 45,050,993 | 43,365,037 | 41,161,092 | 41,061,090 |


`crank build --release` defaults to `--native-lto auto`: ThinLTO with the
persistent backend cache when `ld.lld` is on PATH, else one C unit. The
detection runs once per process (`native_build.release_thinlto_linker`).
`auto` resolves to `none` for debug and Wasm-only builds, so it never fails.
Use `--native-lto thin` or `full` to require LTO (both fail without
`ld.lld`), or `none` to force one unit. The API accepts
`native_lto="auto"|"none"|"thin"|"full"`; its default stays `none`, so
library callers keep the unit they asked for.
LTO is an explicit compilation/link choice, not a measured speed guarantee.
It can add link work on every rebuild even when module objects are reused.
Debug builds retain `-O0 -g` unless `--release` is supplied; checked arithmetic,
conservative floating-point options, runtime cleanup and the public scalar ABI
are unchanged. LTO applies only to native outputs in mixed-target builds.
Wasm-only builds reject a native LTO request. LTO caches contain LLVM bitcode
objects; the mode, resolved LLD path and linker binary content participate in
cache identity and are recorded in `.native-cache/build.json`. Changing LTO
mode or linker invalidates reuse.
ThinLTO links also use LLD's persistent backend cache (see below); full LTO has
no backend cache, since it optimizes the merged program as one module.

## Release builds with both inlining and reuse

A one-unit release build inlines across modules but recompiles the whole
program after any edit. Per-module objects reuse unchanged modules but, without
LTO, call across modules through real frames. Three ways to have both were
considered.

### ThinLTO with a persistent backend cache (implemented)

`--release --native-lto thin` compiles each module to a ThinLTO bitcode object,
reused through the object cache above. The link runs the thin link (merge the
module summaries, decide which functions each module imports, resolve symbols)
and then one optimization and code generation backend job per module. Each
ThinLTO link passes LLD `--thinlto-cache-dir=OUTPUT/.native-cache/thinlto`.
LLD keys each backend job on the module's bitcode hash, the hashes of every
function it imports and of the modules they come from, symbol resolutions and
linkage after internalization, the LTO configuration (optimization level, CPU,
options) and the LLVM version, and reuses the native object of a matching job.

After an edit, therefore:

- the edited module's object is recompiled to bitcode (front end and the
  pre-link pipeline only, the cheaper half of `-O3`);
- the thin link runs in full; it reads summaries, not bodies, and is linear
  in the number of modules;
- backend jobs rerun for the edited module and for every module that imports
  a function from it; every other module's native code comes from the cache.

Cross-module inlining comes from function import: a callee in another module
is copied into the caller's backend job as `available_externally` and offered
to the normal `-O3` inliner. Two things differ from one unit: the import limit
(`-import-instr-limit`, 100 IR instructions by default, decaying through call
chains), and the inline cost, since an imported function is not static and gets
no single-use bonus. The second one mattered for word-count; see single-call
functions below.

The cache options are not part of object cache keys: the path differs between
direct and staged builds and changes no object. Staged builds (mixed native and
Wasm with retained Wasm evidence, foreign objects, session builds) seed the
staging cache with hard links to the persistent entries, let LLD write new
entries in staging, and merge them into the persistent cache only when the
whole build succeeds, so a failed build still leaves the output directory
unchanged. LLD prunes the cache while linking: entries unused for 168 hours go
and the directory stays under 1 GiB. Backend jobs run at most
`UNI_NATIVE_JOBS` at a time per link (`--thinlto-jobs`), the bound object
compiles use. A profile records the number of backend
jobs that were not reused as `native_thinlto_backends_compiled`.

Smoke check, not a benchmark (`examples/map-words.crk`,
`crank build ... --target native --release --native-lto thin --native-artifact exe -o DIR`
run twice): the first build left 6 `llvmcache-*` entries, the second build
added none and took 0.40 s wall against 2.04 s for the first (`time`, one run
each, warm disk). `python3 crank_lang/tooling/native_instruction_profile.py --json DIR/program`
reported 320,260 instructions for the ThinLTO program and 321,588 for the
one-unit program; this example is dominated by start-up and says nothing about
hot-loop inlining. The code point and fmt-ints programs in the table above are
the comparison still to run (untested).

Edit-loop check, also one run per step, not a benchmark:

```sh
python3 scripts/release_incremental_compare.py examples/compiler-workload/main.crk \
    examples/compiler-workload/evaluator.crk \
    --replace "digest * 131 + value" "digest * 137 + value" -o SCRATCH/compare
```

| mode        | clean build | unchanged rebuild | body edit rebuild | instructions |
|-------------|------------:|------------------:|------------------:|-------------:|
| one unit    | 2.488 s | 0.642 s | 2.413 s | 385,900 |
| thin cached | 1.305 s | 0.597 s | 0.824 s | 389,401 |
| one unit, after single-call marking    | 1.917 s | 0.488 s | 1.851 s | 385,899 |
| thin cached, after single-call marking | 1.309 s | 0.512 s | 1.175 s | 389,044 |

Before single-call marking (below) LLD reran 1 of the 10 backend jobs after
the body edit; after it, 2 of 11, because `evaluate` has one call site and is
now inlined into `main`, whose backend job imports it. Wall times of the two
runs of the same mode differ by up to 25 %, so only the ordering is a result. The clean ThinLTO
build is faster because module objects and backend jobs run in parallel while
the one unit compiles serially. The 0.9 % instruction difference is on a
start-up dominated run and needs the hot-loop programs before any conclusion.
Internal C symbols were numbered by position (`u_function_<index>`, and
specializations by creation order), so an edit that added a function renamed
every later symbol, changed the common header and rebuilt every module object
and every backend job (10 of 10 in the same check, adding a private function
`release_probe` to the evaluator). Symbols are now named by the function, or
for a specialization by its function and compile-time arguments
(`crank_lang/ir/stable_names.py`); the same edit then reran 2 of the
10 backend jobs (the evaluator and `main`, which inlines its single-call
`evaluate`). Shared function signatures were also all in the common header, so
adding or changing a function another module calls recompiled every object;
each unit now declares the shared functions it defines or calls. The checker's own names still hold a number per module, copy
and closure (`m3__push`, `push__ct_2`, `closure4__main`), and those follow the
order in which the program meets them, so one more import in `main` renamed
functions in every other module. The C backend replaces each number by what it
stands for: a module by its path as imports spell it (`core:map`,
`geo:shapes/area`, or the path from the folder of the entry), a closure by its
place in its function, a copy by the function and what was substituted. Types
and constant tables are named by a digest of their own description in the same
way. A C name is the readable end of that text and 12 hexadecimal digits of its
SHA-256; none holds a folder of the machine. `module.ir.json` maps the
checker's names to the C names in `c_symbols`.

Stable names were not enough: the text of the common header is in the key of
every object, and it held the types, constant tables, helpers and inline
functions of the whole program. A new record in `main` therefore still
compiled everything. The common header is now the C runtime and the checks of
its scalar types. Each unit starts with the definitions it needs itself
(`CBackend.generate`, `prologue`), placed after what they name; that order
follows from the needs alone, so it is the same whatever the rest of the
program holds. A type brings the `_Static_assert` lines of its size and
offsets into each unit that uses it, so two units cannot disagree about a
value that they pass to each other.

Some edits still compile more than the edited module:

- the first or last use of something that changes the runtime text (arenas,
  files, folders, float printing, C imports, threads, a memory limit) changes
  the common header, and with it every object. Every module's debug info also
  records the header's name and MD5 checksum, so the ThinLTO backend cache does
  not help there;
- a new instance of a generic function is in the unit of the module that
  declares the function;
- whether a function is `static`, or marked `UNI_SINGLE_CALL`, depends on its
  callers in other modules;
- the dispatchers of `own fn` values depend on every closure in the program.

### Single-call functions across units (implemented)

The first ThinLTO word-count build ran more instructions than one unit.
`-Rpass=inline` on the one-unit source shows why: every function there is
`static inline` and core.map `increment` has a single call site, so Clang
adds its last-call-to-static bonus (cost about -13,600 against threshold 325)
and inlines it whatever its size. In split units `increment` is external;
ThinLTO imports it as `available_externally`, which gets no such bonus, and
the remark is "too costly to inline (cost=1000, threshold=45)". Raising the
import limit (`-import-instr-limit` 100 to 3000) changed nothing; raising
`-inline-threshold` and `-inline-cold-callsite-threshold` globally to 1100
did close the gap, but for every call in the program.

The emitter therefore marks the shared functions that have exactly one call
site in the IR (not self-recursive, not a `noinline` growth path) with
`UNI_SINGLE_CALL`, which is `__attribute__((always_inline))` when the
compiler optimizes (`__OPTIMIZE__`) and empty at `-O0`. Only split units use
it; the one-unit source keeps `static inline` and is unchanged.

word-count, 400,000 words of 1,500 distinct (`examples/word-count.crk`, input
of 100 lines of 4,000 generated words), user-space instructions from
`python3 crank_lang/tooling/native_instruction_profile.py --json --input FILE PROGRAM`, one run
each:

| build                                         | instructions |
|-----------------------------------------------|-------------:|
| `--release` (one unit)                        | 69,682,899 |
| `--release --native-lto full`                 | 68,819,975 |
| `--release --native-lto thin`, before marking | 71,801,044 |
| `--release --native-lto thin`, after marking  | 67,523,512 |

This is one program and one run per build; the code point and fmt-ints
programs and the benchmark gate are still to run (untested).

### Call-graph-driven `available_externally` bodies (not implemented)

The emitter knows the call graph. For each module it could emit, beside its
own functions, a copy of each cross-module callee it actually calls, marked so
the copy is used only for inlining: in C, `extern inline` under C99 rules
(GNU `__attribute__((gnu_inline))`) gives exactly LLVM's
`available_externally`. There is no line limit: the inliner decides, as in
one unit. Costs:

- the copy is part of the caller's source, so editing a callee's body changes
  every caller module's key and recompiles them all at `-O3`, front end
  included; ThinLTO reruns only their backend jobs from cached bitcode;
- copies must close over what the callee calls in turn (transitively, or the
  inliner stops at the first non-copied level), and over the types and
  helpers it needs;
- every importing module parses and optimizes the copied bodies again, so
  clean release builds get slower roughly in proportion to fan-in;
- a hand-written import policy duplicates what the ThinLTO thin link already
  computes from summaries, with profile-free heuristics of our own.

It works without LLD and keeps plain `.o` files; that is its only advantage.
Expected outcome: code equal to one unit, edits to widely used library
functions as slow as today's one-unit rebuild.

### A function-level cache inside one unit (not implemented)

Keep one translation unit but reuse per-function work. Clang has no such
cache: optimization is module-wide (inlining changes callers, interprocedural
passes see every function), so a cached optimized function is valid only if
everything it inlined and every fact derived from its callers is unchanged.
Building that means implementing a summary-and-import scheme inside our own
emitter, which is ThinLTO again without LLVM's keys. Reusing only the
front end (caching emitted C per function, which the semantic session already
does) saves the cheap part; the `-O3` pipeline over the whole unit remains.
Expected outcome: little saving for large engineering cost.

### Recommendation

ThinLTO with the persistent cache, plus single-call marking, gives one-unit
inlining within the import limit and reuses both object compilation and
backend code generation for unchanged modules. It requires LLD, which the release CI already pins. Once the
code point and fmt-ints programs confirm instruction counts within noise of
one unit, `--release` could select ThinLTO by default when LLD is present,
leaving one unit for toolchains without it.

### Default ThinLTO for `--release` (implemented)

`--release` now selects ThinLTO when `ld.lld` is present (see the LTO note
above). User-space instructions, `crank build FILE --target native --release
--native-artifact exe --native-lto none|auto`, then
`python3 crank_lang/tooling/native_instruction_profile.py --json [--input FILE] PROGRAM`, one
run each (word-count repeated twice: within 2,000 instructions):

| program | one unit | ThinLTO before | ThinLTO after reachable single calls |
|---------|---------:|---------------:|-------------------------------------:|
| word-count, `benchmark_programs` medium input (100,000 words) | 29,851,409 | 30,433,437 | 30,509,345 |
| fmt-ints, 100000 rounds | 37,605,880 | 42,058,055 | 38,691,947 |
| code point hand loop, 1e6 rounds | 1,170,241,411 | 1,170,241,611 | 1,170,241,593 |

ThinLTO stays above one unit: +2.2 % on word-count and +2.9 % on fmt-ints;
the code point loop is equal. The fmt-ints gap was 11.8 % because
`decimal_u64` stayed a call: `decimal_i64`, exported by
core.format_digits but never called, also calls it, so it had two call sites
and no `UNI_SINGLE_CALL` mark, while one unit drops the dead caller and
inlines. Single-call counting now starts from reachable functions (entry
exports, `main`, tests, native-shared functions and functions used as
values). Bodies over `SINGLE_CALL_INLINE_NODES` (120 IR nodes) stay
unmarked: forcing core.text `validate` (129 nodes), which became single-call
under the new count, cost word-count 1.6M instructions.

Caveats: fmt-ints and core.format_digits are not on this branch; they were
measured on a scratch merge of perf/fmt-digits whose header-inline rule was
dropped. The code point for-in program needs the iteration branches and was
not measured (untested). The benchmark gate ran on this default (tools/bench/bench_changed.py
--base origin/dev --candidate HEAD --samples 1 --max-count-increase 1
--exclude-suites config-arena, exit 0 on 2a0b674).

`.native-cache/build.json` lists each unit, its object path and content key, and
whether the latest object build reused it. A native unit contains every concrete
function whose source token belongs to that module. A generic specialization has
one defining module and one emitted definition, even when several importing
modules call it. Distinct concrete specializations remain distinct; no type
erasure or speculative generic merging is performed. Private functions and
runtime data have hidden native visibility. Runtime allocator counters and arena
slots have exactly one definition shared across translation units.

Object keys include generated module content, the complete common runtime/ABI
header, compile options (including optimization and PIC), compiler executable
content and identity, driver defaults/target, relevant tool environment and the
resolved contents of included headers, including system headers. Include paths
are resolved afresh each build so a newly shadowed header also invalidates reuse.
The compiler identity probe and include scan still run in full on every build;
they run concurrently because neither depends on the other.
The emitted common header is the runtime with its access helpers; each unit
holds the types, constant tables, checked-operation helpers and declarations it
uses. Changing the common header conservatively invalidates every object. A
body-only edit that leaves it unchanged rebuilds only its source module. Temporary names restart per function so earlier function
body edits do not renumber temporaries in otherwise unchanged modules, and
internal function symbols are derived from function names (see above), so
adding a function does not rename functions in other modules.

Units missing from the cache compile concurrently, at most `UNI_NATIVE_JOBS`
at a time. When the variable is unset the bound is the number of CPUs available
to the process; when set it must be a positive decimal integer, and any other
value is rejected before native work starts. `UNI_NATIVE_JOBS=1` compiles each
unit before the next one's source is generated. Concurrency does not change
object keys, object bytes, object order or `.native-cache/build.json`: every
compile writes a private temporary, and publication waits for all scheduled
compiles and then proceeds in unit order. When compiles fail, the build reports
the failure of the earliest failing unit in unit order and leaves the cache
exactly as a one-job build would: units before it are published, and later
units leave no object, receipt or new source file, even if they compiled.

Objects are published only after successful compilation and receive an atomic
receipt containing their digest. Missing, malformed or mismatched receipts and
corrupt objects trigger recompilation. Failed compiles cannot publish partial
objects. Native objects remain reusable across mixed native/Wasm builds that
stage outputs to preserve earlier Wasm evidence. Such builds read existing cache
entries and stage all cache writes, publishing them only after every requested
build succeeds. Failure preserves the verified directory, including existing
cache bytes and receipts. Other builds may retain successfully compiled objects
after a later compile or link fails, for reuse on the next attempt.

The cache is local to an output path and is not a remote or trusted artifact
store. Old entries are retained; removing `.native-cache/` forces a clean native
compile. Cache reports describe object compilation, not successful linking of all
requested artifacts.

A linked file is kept when nothing that made it changed: its objects, the command,
the tools and, on Linux, every startup object, library and linker script that the
linker lists in its dependency file, and the folders it searches. Those files are
compared by identity, size and times. What a compiler wrapper or configuration
file adds is asked of `clang -###`. A link is done again when its inputs cannot be
known: a linker without `--dependency-file`, options read from a file (`-Wl,@FILE`),
or an input that changed in the two seconds before the link. macOS and Windows
compare the command, the tools and the objects only. A Wasm module of a compiler
wrapper also depends on the files that its link command names.

Shared header invalidation is
deliberately conservative; adding a helper or changing an aggregate layout may
rebuild modules whose own source bodies did not change.

Focused validation:

```sh
PYTHONPATH=.:tests python -m unittest tests.test_native_incremental tests.test_native_artifacts tests.test_native_parallel
```

## The same files from any folder

A release build gives the same `program`, `module.so`, `libmodule.a` and
`module.wasm`, byte for byte, whatever folder holds the source, the output or the
shell (`tests/test_reproducible_builds.py`). Three rules keep folders out:

- Clang runs in the cache (native) or in the output folder (Wasm), gets bare file
  names, and writes `.` as the compilation folder of the debug info.
- A unit's file in the cache is named after its text, because debug info and bitcode
  hold that name. The object keeps the name of its key, which also covers the machine.
- Keys and the order of units use a C name of the module, never its path.

The compiler and the system headers must be the same: their versions change the code,
and debug info names the folders of the headers.
A debug build also holds the path of each source file, for trap reports, so
it is the same only for sources at the same path. To step through the generated C, give
the debugger its folder: `gdb -d OUTPUT/.native-cache OUTPUT/program`.
