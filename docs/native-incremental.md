# Incremental native object builds

Debug and LTO native builds compile one C translation unit per source module to
a real object with `clang -c`. They also compile a runtime-state unit and, when needed, an entry
unit. The same PIC objects link into `program` and `module.so`. The public scalar
ABI and artifact selection options are unchanged. `module.c` remains the complete,
inspectable monolithic source used by the Clang Wasm backend and profiling tools.

The cache lives in the selected output directory at `.native-cache/`. Repeating a
build with the same output directory reuses matching objects. It still parses,
checks, lowers and emits the complete source program, resolves system includes,
validates cache contents and links requested binaries. This is native object
reuse, not incremental frontend checking or incremental linking.

## Unit rule

One rule decides how native code is split, by build mode:

| build                    | units                        | cross-module inlining |
|--------------------------|------------------------------|-----------------------|
| `--release`, no LTO      | one unit: the whole `module.c` | Clang, within the unit |
| `--release --native-lto` | per-module objects           | the LTO link          |
| debug (`-O0`)            | per-module objects           | none (`-O0` inlines nothing) |

Clang inlines only within a unit, so per-module release objects left every call
into another module (core.map increment, core.text hashing, code point cursor
methods, digit kernels) a real call. A release build therefore compiles the
complete program once; it gives up object reuse, which matters for edit-build
loops that use debug builds. There is no header-inline rule: copying small
cross-unit functions into the shared header as `static inline` helps only
optimizing per-module builds, which no longer exist without LTO, and `-O0`
does not inline them. Functions that grow a buffer (they call `buffer_grow`)
are `noinline` so an inlined slow path does not push its caller's hit path
over Clang's inline budget.

Measured against both header-inline alternatives (user-space instructions,
`uni.py build FILE --target native --release --native-artifact exe`, then
`python3 native_instruction_profile.py --json PROGRAM`):

| program                       | per-module | leaves <= 200 lines | closures <= 256 lines | one unit |
|-------------------------------|-----------:|--------------------:|----------------------:|---------:|
| code point for-in, 1e6 rounds | 2,900,242,646 | 1,254,242,571 | 1,196,242,595 | 1,162,241,458 |
| code point hand loop          | 1,257,242,614 | 1,200,242,569 | 1,200,242,606 | 1,170,241,461 |
| fmt-ints, 100000 rounds       | 45,050,993 | 43,365,037 | 41,161,092 | 41,061,090 |


Use `--native-lto thin` with `--release` to request ThinLTO cross-module
optimization, or `--native-lto full` for full LTO. Both require `ld.lld` on PATH.
The API accepts `native_lto="none"|"thin"|"full"`; `none` is the default.
LTO is an explicit compilation/link choice, not a measured speed guarantee.
It can add link work on every rebuild even when module objects are reused.
Debug builds retain `-O0 -g` unless `--release` is supplied; checked arithmetic,
conservative floating-point options, runtime cleanup and the public scalar ABI
are unchanged. LTO applies only to native outputs in mixed-target builds.
Wasm-only builds reject a native LTO request. LTO caches contain LLVM bitcode
objects; the mode, resolved LLD path and linker binary content participate in
cache identity and are recorded in `.native-cache/build.json`. Changing LTO
mode or linker invalidates reuse. The linker still executes on every build;
there is no separate persistent ThinLTO link cache.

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
The emitted common header includes all concrete signatures, layouts, access
helpers and checked-operation helpers. Changing it conservatively invalidates
every object. A body-only edit that leaves this common header unchanged rebuilds
only its source module. Temporary names restart per function so earlier function
body edits do not renumber temporaries in otherwise unchanged modules.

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
requested artifacts. Linked artifacts are not reused: the system linker also
reads startup objects, libraries and linker scripts found by search, and resolves
shared-library dependencies through paths it does not report, so an unchanged
link cannot be proven without running it. Shared header invalidation is
deliberately conservative; adding a helper, changing an aggregate layout or
changing monomorphization order may rebuild modules whose own source bodies did
not change.

Focused validation:

```sh
PYTHONPATH=.:tests python -m unittest tests.test_native_incremental tests.test_native_artifacts tests.test_native_parallel
```
