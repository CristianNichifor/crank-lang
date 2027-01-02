# Crank compiler guide

Crank uses a Python bootstrap compiler. Its interpreter, native backend
and two Wasm backends share checked, specialized IR. Native builds use
Clang. Direct Wasm emits the module in Python. Clang Wasm compiles the C
output and links with `wasm-ld`.

The [experimental snapshot quickstart](mvp-quickstart.md) provides a
commit-pinned source package and native/direct/Clang Wasm smoke checks.
[Configuration application benchmarks](../../benchmarks/config/RESULTS.md) compare
equivalent C, Rust, Go and Zig ports with the Crank backends.

## Project status

Original code and documentation are licensed under [Apache-2.0 OR MIT](../../LICENSE),
at your option. Copyright (c) 2026 Cristian Nichifor / CN Webify.

Crank is a work in progress. See [the implementation roadmap](../../ROADMAP.md)
for completed, validated and pending foundations. Published benchmark archives
record specific local experiments, not universal performance guarantees.

## Run a program

Run these commands from the repository root.

```sh
./crank run examples/telemetry.crk
./crank run examples/telemetry.crk --backend native
./crank run examples/telemetry.crk --backend wasm
```

Words after `--` are the arguments of the program (`os.args`), options included:
`./crank run FILE --backend native -- -c text`.

All three run the **whole program**, including records, arrays, generic mutable
slices, contexts, and errors. The telemetry driver remains an in-memory simulation;
it does not contact a server.

Two runs at the same time never share files, also not of one file or of two files
with the same name. `outputs/local` keeps the compiled objects of the 32 programs run
last, so the next run of one of them is faster.

Build persistent artifacts and run the executable independently of Python:

```sh
./crank build examples/telemetry.crk -o outputs/telemetry
./outputs/telemetry/program
node runtime/js/wasm-call.mjs outputs/telemetry __run
```

Without `-o`, each source file gets a folder of its own in `outputs/build`; the
command prints the files. A later build removes it once the source file is gone.

Python 3.10+ runs the compiler/interpreter. Native compilation needs Clang; Wasm
also needs wasm-ld. Node runs the supplied Wasm host. The compiler/interpreter have no third-party
Python dependencies. Install the target toolchains separately; optional Wasmtime
validation uses its pinned Python dependency. See [CI setup](ci.md) for
reproducible runner commands and [contributing](../../CONTRIBUTING.md) for the full gate.

## Try the real multi-file CLI

```sh
./crank build examples/cli/main.crk -o outputs/byte-report
./outputs/byte-report/program < examples/cli/sample.txt
node runtime/js/wasm-call.mjs outputs/byte-report __run < examples/cli/sample.txt
```

The app imports `core.bytes` and `core.io`, reads stdin into an owning byte buffer,
counts bytes/lines/digits, computes a byte checksum, and automatically frees storage.
Both compiled targets produce:

```text
bytes: 19
lines: 2
digits: 5
checksum: 1391
```

This checksum is a simple byte sum, not a cryptographic checksum.

## Test and inspect

Use [`crank guide`](offline-guide.md) for syntax and
[`crank api FILE --contracts-only`](module-api.md) for the public declarations of a module.
[`crank check FILE --json`](diagnostic-fixes.md) can include an edit for a diagnostic.
Review the replacement against the reported source revision and check again after applying it.

Use [`crank check --budgets`](project-budgets.md) to enforce project limits.
For a regression test on a specific generated function, use a
[code generation fixture](codegen-budgets.md).

```sh
./crank test examples/buffers.crk --backend all
./crank verify
./crank check examples/telemetry.crk --json
./crank env examples/telemetry.crk --target native --json
./crank ast examples/telemetry.crk
./crank ir examples/telemetry.crk
./crank tokens examples/telemetry.crk
./crank demo
./crank fmt --check examples/telemetry.crk
```

Use [`crank env`](../reference/build-defaults.md#inspect-the-settings-with-crank-env)
to inspect the selected entry, build settings and host tools without
building the program. Version checks can run tools from `PATH`.

An editor or a coding agent that checks after each edit can add `--cache on`:
`./crank check FILE --json --cache on` checks only the modules that an edit
can reach. The object is the one of the ordinary check, except that
`functions` is `null`. The results are kept in `.crank-cache/` beside the file.

On Linux, `crank build --cache on` stops at once when its output is what the same
command, sources, compiler and tools made last time. It is off by default, and
[native builds](../internals/native-incremental.md#builds-with-nothing-to-do)
lists what is compared.

### Check on every save

`./crank check FILE --watch` checks once, stays, and checks again when a file
that the answer depends on changes. It keeps the checked modules in memory, so
an edit costs the check of the modules that it can reach, without the start of
a process. Each answer is the one of a new `crank check`.

```text
== round 1
Type and access checks passed.
[1094.03 ms; 0 interpreter steps]
== round 1: ok, watching 90 paths
== round 2: store.crk changed
store.crk:267:29: error[E101]: Unknown name 'missing'
...
== round 2: failed, watching 90 paths
```

With `--json`, each answer is one line with the object of `--json --cache on`
and two more fields. `round` counts from 1. `changed` lists the full paths
whose change led to this answer, and is empty in round 1. Write the file, then
read one line:

```json
{"ok": true, "output": ["Type and access checks passed."], "...": "...", "round": 2, "changed": ["/work/kv/store.crk"]}
```

- Watched are the sources of the program, the places where a missing import was
  looked for, `crank.toml`, `crank.lock` and the files for other targets.
- A save that leaves the bytes as they were gives no answer, so do not wait for
  one. Several files saved together give one answer or more; the last one holds.
- A file that is gone or empty is checked after 0.2 seconds, because an editor
  may be between two steps of a save. Files that change during a check are
  checked again. After three interrupted attempts the watcher reports the
  last attempt and starts a new round for the changes it detected. During
  continuous saves an intermediate result can describe an earlier revision.
- Ctrl-C ends the command with status 130. A reader that closes the pipe ends it
  with status 0 (on Windows, at the next answer).
- `--cache` is refused, since the results are in memory. With `--strict-unsafe`,
  `--target` or `--explain-generics`, and for a program with a fault, each round
  checks the whole program.
- The compiler itself is not watched. Start the command again after an update.

### Build on every save

`./crank build FILE --watch -o OUT` builds the native program once, stays, and
builds it again when a file that it was made from changes. It watches, answers
and ends as `crank check --watch` does. It does not start the program.

```text
== round 1
out/module.c
...
out/program
== round 1: ok, watching 103 paths
== round 2: store.crk changed
store.crk:267:29: error[E101]: Unknown name 'missing'
...
== round 2: failed, watching 103 paths
```

- It takes the options of `crank build --target native --native-artifact exe`,
  `--release` included, and makes the same files.
- The files in `OUT` are replaced when the new program is complete. After an
  edit with an error they stay those of the last good build.
- Foreign objects, bitcode, headers and the headers that those include are
  watched too. Native builds also track the selected Clang executable and
  previously selected link libraries, including removal and restoration.
  Updating or restoring a C runtime header read by the build also triggers a
  rebuild. Restart after updating system headers or the running Crank compiler.
- `--watch-compiler fresh` is the default. Each round checks and lowers the
  whole program in the same process. Clang compiles only the parts of the C
  that changed.
- `--watch-compiler incremental` opts into keeping checked and lowered
  modules between saves on hosted Linux builds. Scalar builds can also reuse
  emitted C function bodies. If you omit the file and change `entry` under
  `[build]` in `crank.toml`, the watcher keeps separate compiler state for
  up to two entries. Switching back revalidates the sources and imports.
  Only the selected entry and its inputs trigger rebuilds. The two entries
  can each retain their own copy of shared modules in memory. Selecting a
  third evicts the least recently used entry. Stopping the watch releases
  both. With `--check-items`, the compiler checks
  documentation in the selected project files on every successful lowering
  before publishing the build. The compiler falls back to a fresh build for
  source errors and for unsupported modules or options, such as task deadlines,
  linked projects with permission tables, `--verify-ir` and memory limits. The IR and layout reports use
  the session's internal numbering and can differ from the reports of a fresh build.
- `--cache`, `--reproduce-check`, `--emit c`, the freestanding profile and all
  options for Wasm are refused.
- Windows does not replace a program that runs. The round then fails and names
  the file, and the next save after the program has ended builds it again.

On hosted Linux you can also watch a shared library. Give the watcher its
own output directory on a filesystem that supports hard links.

```sh
./crank build library.crk --watch --watch-compiler incremental --native-artifact shared --build-facts -o out
```

The watcher stages the library, bindings and requested build receipt. It
installs the receipt last and restores the previous files if a replacement
fails. If restoration itself fails, the diagnostic names the recovery
directory. Wait for the round to finish before opening the new library.
Readers can see different generations of individual files during installation,
and a crash can interrupt it. Existing clients can keep the previously loaded
image until they reopen it.

On later saves the watcher can keep the timestamps of unchanged generated
headers and `module_ctypes.py` so clients can reuse compiled files. It
compares bytes and file modes for regular files up to 64 KiB that still
belong to this watcher. It always publishes the new shared library and
any requested receipt.

Eligible projects can reuse checked Crank modules with explicit foreign
objects, bitcode, headers, link libraries or pinned `c-inputs.toml` files.
The watcher rechecks the lock on each save and can follow private C
functions into dependencies. It supports scalar arguments and numeric
slices, including mutable slices, with scalar or void results. The entry
module and its dependencies can also import functions that take or return
supported C records by value, or take slices of those records. Each module
must declare the complete layout that its own imports use. In a dependency,
keep the layout private and out of the signatures that other modules use.

The [Zstandard example](../../examples/native-c-zstd/README.md) can keep
its checked modules between saves. Add `--watch --watch-compiler incremental`
to its build command. A stream helper in `core:io` can accept a `task.Cancel`
and call `task.check` without starting a worker. A linked program that
spawns tasks still needs the whole call graph checked.

Records behind pointers, opaque records, `pub` layouts in dependencies and
different layouts with one C name still need a whole-program check. So
does a dependency layout whose generated C name would differ from that of
a fresh build, for example after an edit reorders the imports.
The backend still validates the
link inputs on each build. A change to a foreign input can require a new
link even when every Crank source file is unchanged.

For statement and branch coverage on the interpreter, run
`./crank test tests/fixtures/coverage/main.crk --coverage`. To observe
the code that Clang runs, use the native test runner.

```sh
./crank test tests/fixtures/coverage/main.crk --backend native --native-coverage --json
```

The `native_coverage` object gives covered and total emitted statement
lines and each file's missed line numbers. This example covers six of ten.
The native runner counts a user line when an instrumented statement starts.
A hit survives an expected trap. The denominator includes emitted statements
in unselected tests. A line with multiple statements counts once. Compiler
lowering may introduce or remove statements. Bundled modules, branch counts,
separate match arm and defer sites, and documentation examples are excluded.

The runner compiles one instrumented C unit and uses a separate process and
shared bitmap per test. The bitmap needs one host byte per emitted line,
with a minimum of one byte. Its storage is outside the guest allocation budget.
Use ordinary builds for performance measurements.

Run the differential fuzzer on generated programs with a reproducible seed.
Each seed compares printed bytes and outcomes across the interpreter, native
C, Clang Wasm and Direct Wasm. Matching traps count as agreement.

```sh
./crank fuzz --seed 17 --count 4
./crank fuzz --seed 17 --profile elision --release --json
```

The command defaults to one seed starting at zero. `--count` accepts 1–100
consecutive unsigned 64-bit seeds. The default `mixed` profile generates a
mix of language features. The `elision` profile exercises check-elision boundaries. The
`locals` profile reuses a few variables across branches, loops, early exits and copies.
Use `./crank fuzz --profile simd --count 8` to cover all signed and unsigned
integer vector shapes. The generator combines wrapping addition, lane replacement,
extraction and equality. This exercises the default backend settings.
Clang, wasm-ld and Node are required. Generated source and build artifacts
live in temporary directories, which are cleaned up after each seed.
Run a reported replay command with the same compiler to regenerate a failing
case. The exit status is 1 if any seed diverges, errors, or is inconclusive
(for example, because it exceeded the interpreter step budget). `--json`
prints a report including each outcome and the replay commands for failures.

For a single seed, add `--minimize` to replay a divergence and try up to
32 line or block deletions. The reducer keeps the same groups of agreeing
backends and each backend's exit code or trap status. Output may change.
The text report prints the reduced program. JSON includes it as
`reproducer`, or records a `reduction_error` if replay or reduction fails.
The original divergence still exits with status 1.
Seeds that agree require no extra builds.

To compare your own program's stdin across backends, use `crank fuzz --replay`.
See [application input replay](fuzz-inputs.md) for running a mutation campaign
and reproducing a saved finding.

`fmt` rewrites files in the one canonical layout and `fmt --check` only
reports files that differ (exit 1); see [docs/guides/formatter.md](formatter.md).

`./crank lsp` serves the Language Server Protocol on stdio:
diagnostics, definition, references, highlights, hover, rename, signature
help, completion, inlay hints for inferred binding types, document and
workspace symbols, folding, semantic tokens, quick fixes from "did you mean"
hints and formatting. Names resolve through
the checker (an index sink records what each name was bound to), and
positions use UTF-16 columns unless the client offers UTF-32.

An edit to an imported module refreshes diagnostics in its open importers,
including those that import it indirectly. Open buffers take precedence over
disk contents until closed. For edits outside the editor, configure the client
to send `workspace/didChangeWatchedFiles` for `*.crk`, `crank.toml` and
`crank.lock`. Creating or deleting a source file can change module resolution,
so those notifications and project configuration changes recheck all open
entries.

`test --backend all` executes embedded tests through the interpreter, native
library, and Wasm module. `verify` checks output agreement in debug and optimized
builds, expected compile-time rejections, runtime traps, and address/undefined-
behavior/leak sanitizers. Its machine-readable report is
`outputs/conformance/report.json`. LeakSanitizer needs a normal process environment;
it cannot run under a ptrace-based sandbox.

`report unsafe` lists what a compliance review of native code asks for, over
the entry file and every module it imports:

```sh
./crank report unsafe examples/native-c-interop/main.crk --link-library c
./crank report unsafe app/main.crk --json
./crank report unsafe app/main.crk --check
```

Each line is the library that owns the file, `file:line`, the kind and the
line of `[permissions]` in `crank.toml` that allows it:

| Kind | What it is | Permission |
| --- | --- | --- |
| `unsafe` | an `unsafe { }` block | `"unsafe"` |
| `extern` | an `extern "C" fn` declaration | `"extern"` |
| `callback` | an `extern "C" fn` with a body, which C calls by its symbol | `"extern"` |
| `export` | an `export extern "C" fn` | none |
| `foreign-object`, `foreign-bitcode`, `link-library` | a native input given with the option of that name; counts for `project`, or for the library whose `c-inputs.toml` names it | `"extern"` |

The list is read from the source, so it includes functions that nothing
calls, which E410 never refuses. Code in `base:` and `core:` counts for the
code that calls it. Without a `[permissions]` table every place is allowed.
`--json` prints the same places under the schema `crank.unsafe_report`
(version 1), and `--check` exits 1 when a place is not allowed.

`sbom` prints the bill of materials of a project that has a `crank.lock`:

```sh
./crank sbom app > app.spdx.json
./crank sbom app --format cyclonedx > app.cdx.json
```

The default is SPDX 2.3 JSON; `--format cyclonedx` gives CycloneDX 1.5 JSON.
Both list the package with its own source files (hashed as the document is
written and marked as not locked), each named root of `crank.lock` with the
SHA-256 of its tree and the SHA-1 and SHA-256 of every file, the native
inputs given with `--foreign-object`, `--foreign-bitcode` and
`--link-library`, the compiler identity that pins `base:` and
`core:`, and the places of `report unsafe` (SPDX annotations and CycloneDX
properties that start with `crank:unsafe`). The same sources give the same
bytes; `SOURCE_DATE_EPOCH` sets the SPDX creation date, which is otherwise
the epoch. Without a `crank.lock` the command exits 2.

`./crank bounds prog.crk` lists every element access whose bounds check the
native build keeps, one line each, and ends with the totals:

```text
prog.crk:14:18: slice read: no guard gives `at + 1 < source.len` on every path here, unwritten since
prog.crk:18:9: array write: no guard gives `at < 4` (the array size) on every path here
2 bounds checks kept (2 in the emitted C), 2 removed
```

A line has the position of the access, its kind (the indexed type, then
`read` or `write`) and the missing fact: what the emitter would have needed to
remove the check (the rules are in `crank_lang/ir/bounds_facts.py`). A slice or buffer whose
length may change keeps a fact only up to the next use that may change it. It covers
the modules the program imports too. An access in a generic function is one
line, kept when any copy keeps its check; the count in parentheses is the
number of checks in the emitted C, where each copy has its own. `--json`
prints the same as one document (`schema` `crank.bounds_checks`, with
`kept`, `proven`, `emitted` and `checks`: `file`, `line`, `column`, `kind`,
`missing`). The report is for the native C backend; ranges (`a[lo..hi]`) and
word reads are not in it.

Use `./crank --explain-checks prog.crk` for a suggested next step at each
retained check. For example, `[view_length]` means the compiler needs a
length guard after any operation that could resize the view. Handle a
shorter view according to the program's requirements. Rerun the report
to see whether the compiler could prove the access safe.

`./crank --explain-checks prog.crk --json` emits version 2 of
`crank.bounds_checks`. Each check keeps the version 1 fields and adds
`reason_id`, `suggestion` and `span`. The span starts at `[` and ends just
after the matching `]`. Both `span.start` and `span.end` contain one-based
`line` and `column` values counted in source characters. A synthesized
access without matching brackets marks one character at its reported
position. Use `reason_id` for tooling. The wording of the advice may change.

| Reason ID | What to inspect |
| --- | --- |
| `array_guard` | Index compared with the fixed array size |
| `view_guard` | Index compared with the current slice or buffer length |
| `literal_length` | Minimum length required by a constant index |
| `subtraction_bounds` | Both bounds of an index before subtraction |
| `index_expression` | Computed index that could be named and checked once |
| `index_alias` | An index whose address was taken |
| `view_expression` | A view expression whose length cannot be tracked |
| `view_length` | Changes to the length since the last guard |
| `view_alias` | A loan or address that may allow a length change |
| `unsupported_base` | An indexed type outside the current proof rules |

`demo` is a quicker smoke demonstration. `--steps` controls the interpreter's
execution budget. Compiled CLI executions have a 30-second launcher timeout;
directly executing a generated binary has no language-level instruction budget.

### Verify compiler passes

Use `crank build FILE --verify-ir` with the usual target and backend
options. An invariant failure reports `I001` with the first failing
checkpoint, target, function and source location where available.
A successful build writes the same artifacts as an ordinary build.
Direct artifact reuse is bypassed so the current lowering and emission
passes run. When a backend receives already-lowered IR, it checks that
IR on entry as well.

The corpus phase of `./crank verify` runs the same checks while lowering
and building the positive and trap fixtures. Reproduce a failure with
the reported fixture, target and `--verify-ir`. For example, run
`./crank build tests/pass/dyn-loan.crk --target wasm --wasm-backend direct --verify-ir`.

The checks cover concrete call signatures, task handle joins, planned
last-use drops, slab-brand proofs and surviving function references.
The verifier replays explicit moves and drops using concrete binding
identities. It checks uses after a possible move, moves of borrowed
storage and moves that invalidate a defer. Before accepting a last-use
drop, it recomputes liveness on a private copy and follows recorded
view and arena origins to the owners they keep alive.
At C and Direct Wasm emission, each structured exit checks deferred
actions and live owners in scope order. A propagating typed failure
checks that pending temporaries are handled before their scope's
defers. A return must unwind the whole function. The C return plan
also checks that cleanup precedes the return transfer.
Direct Wasm also checks instruction references and control nesting after
inlining and each instruction rewrite, then checks final references and
statement offsets. The mandatory structural and source safety checks
continue to run in every build. Cleanup verification uses the owner's
state at emission. The verifier also checks lexical visibility and
initialization, `MustConsume` obligations on exits, allocator operation
rewrites and task signatures after pruning. Direct Wasm checks the
serialized bodies, local types, stack frames and source offsets.

The verifier follows mutable slice parameters through branches and loops.
A saved view retains its original backing storage when a later assignment
redirects the parameter. For simultaneous loans through different descriptors,
the verifier compares ranges relative to the backing storage and assumes
dynamic indices can coincide. It can replay an offset-changing assignment or a
helper that narrows a slice on different return paths. Nested calls map each
argument back to the caller, even if a helper reorders the arguments.
Each subrange uses the length of the view it slices. A loop that repeatedly
narrows the same view can leave only an enclosing range. Two disjoint
windows inside that range may still need a separate proof.

The verifier also checks range induction and selected integer check omissions.
See the [verification table](../design/full-language-spec.md#ir-semantics-and-verification)
for examples and limits. Cleanup checks stop before optimized machine code.

### Debug a native program

A build without `--release` maps its code to source lines, so gdb and lldb stop at them:

```sh
./crank build main.crk -o out --target native
gdb -ex "break main.crk:12" -ex run out/program
```

Clang Wasm has the same line table; Direct Wasm has none. Variables and functions appear
under their C names (`u_total_4` for `total`). After a failed check the first frames are
runtime helpers: `up` leads to the source line, which the trap report names too. The C
of `--emit c` and of `--release` has no `#line`.

## Real programs and comparisons

Two stdin-driven programs exercise the current language without external dependencies:

- [Expression evaluator](../../examples/expression-evaluator.crk): checked integer arithmetic,
  precedence, parentheses, unary minus and a summary across input lines.
- [Packet report](../../examples/packet-report.crk): validates binary frames, checks their
  checksums and reports counts, payload sizes and a rolling digest.

Each has equivalent C, Rust, Go and Zig sources and documented protocols under
[benchmarks/programs](../../benchmarks/programs/README.md). Run the evaluator directly:

```sh
./crank run examples/expression-evaluator.crk --backend direct-wasm < benchmarks/programs/expressions/sample.txt
```

It prints `4 20`. The playground also accepts expression input in its Wasm input
field. For packet input, follow the binary sample in the
[packet protocol](../../benchmarks/programs/packets/README.md).

Validate identical results before collecting measurements:

```sh
python3 tools/bench/benchmark_programs.py validate
python3 tools/bench/benchmark_programs.py measure --samples 5
```

Reports include exact inputs/results, versions, flags, source/artifact hashes and
raw timings. Native process latency, Wasm guest execution and compilation stages
are separate measurements; build cache and buffering differences are documented.
The [recorded local baseline](../../benchmarks/programs/RESULTS.md) includes all raw samples.

## Experimental direct Wasm

The supported scalar, aggregate, error-handling, ownership and capability features can emit `.wasm` directly from Python, without Clang or WAT
conversion tools. The default Wasm backend still uses Clang and supports the full
current language.

```sh
./crank test examples/direct-scalar.crk --backend direct-wasm
./crank run examples/direct-scalar.crk --backend direct-wasm
./crank build examples/direct-scalar.crk --target wasm --wasm-backend direct -o outputs/direct-scalar
node runtime/js/wasm-call.mjs outputs/direct-scalar factorial 5
./crank test examples/direct-aggregates.crk --backend direct-wasm
./crank test examples/direct-errors.crk --backend direct-wasm
./crank test examples/direct-ownership.crk --backend direct-wasm
./crank test examples/direct-capabilities.crk --backend direct-wasm
```

This supports every numeric scalar plus bool/void, checked arithmetic/casts,
local bindings and assignment, calls/recursion, concrete generic specializations,
if/while, break/continue, short-circuit booleans, assertions and `float.sqrt`. Stage 2 adds
fixed arrays, records, plain enums and exhaustive matching, structural equality,
aggregate arguments/results, and mutable parameters with checked addressable storage.
Slice views, checked ranges, inferred-origin returns, and read-only/mutable for-loops
are supported too. The reserved stack is bounded to `[1024, 65536)`; exhaustion traps.
Stage 3 adds error enums and non-owning error unions (including nested unions and
`E!void`), `fail`, `try`, lazy `catch`, and immutable UTF-8 strings. Error-returning
main prints the message of its unhandled error and returns 1; runtime traps remain uncatchable.
Stage 4 adds numeric zero-initialized buffers and explicitly filled copyable aggregate
buffers, independent clones, explicit moves, recursive owner
destruction, and deferred calls on normal and early exits. Freed blocks are reused;
allocation failures return language errors. Traps do not run cleanup.
Stage 5 adds lexical `using`/`with` contexts, formatted `print`, and synchronous
byte I/O through `core:io`. Internal calls pass a hidden context pointer.
Unsupported lowering produces `W001`. Every concrete function is checked,
including unused functions and dead branches, except a function of a `core:` module
that the program does not reach; uninstantiated generic templates
remain outside concrete IR. Direct builds do not accept `--release`.

Direct builds write `module.wasm`, `module.json`, and `module.ir.json`; they emit no
C. I/O imports use the existing JavaScript `env` host contract; error-returning main
also imports `env.write` for its failure diagnostic. See [HOST-ABI.md](../../HOST-ABI.md).
Aggregate/addressable programs use a bounded shadow stack in
linear memory; scalar-only programs retain the memory-free representation.
Static string bytes occupy additional memory above the stack, sized at compilation.
Owning programs allocate from a growable heap above the static data; non-owning
programs retain fixed memory. See `examples/direct-ownership.crk` for reuse and cleanup.
The aggregate calling convention is internal; SPEC.md, "C exports", has the one C and Wasm callers use.
`test --backend all` retains the three full-language
reference execution paths. `verify` additionally compares every supported fixture
against direct Wasm and records unsupported cases separately. Differential tests
include aggregate snapshots, borrowed backing, stack recovery, seeded scalar programs,
numeric boundaries, and exact float bits except
NaN payloads. Node runs the main differential corpus; the second-engine harness
uses SpiderMonkey through GJS when available.

## Browser and terminal playgrounds

```sh
./crank playground
# Open http://127.0.0.1:8765

./crank play
```

The browser can interpret/check/test edited source, inspect its AST, and **compile
and run the current source as Wasm**. Select Clang for the full language or Direct
for the supported subset; start with `direct-scalar.crk`, `direct-aggregates.crk`, or `direct-errors.crk`. Compiling
also loads the current program’s C exports into the call panel. Wasm executes in a worker with a five-second
timeout. The export panel initially loads the prebuilt numeric example; compiling replaces
it with your current program’s exports. To rebuild the initial example, run `./crank build examples/numeric.crk`.

The editor works with one in-memory source file; use the CLI for real module
imports. It does not save edits. The server binds to loopback only; Ctrl+C stops it.
Browser Wasm stdin is empty; browser interpretation has no stdin access. The CLI
provides actual stdin/stdout through the explicit `IO` capability.

## The implemented language

| Facility | Interpreter | Native / core Wasm |
|---|---|---|
| Functions, local inference, UFCS | Yes | Yes |
| Records and fixed arrays | Value copies | Value copies |
| Immutable bindings / exclusive mutable arguments | Checked | Same checks |
| Numeric type-parameter generics | Concrete IR specializations | Concrete specializations |
| Read-only slices | Inferred origins and local/returned views | Pointer/length views |
| Move-only `Buffer(T)` | Explicit moves and cleanup | Allocated storage, moves, cleanup |
| `context`, `using`, `with` | Scoped contexts | Hidden context pointer |
| `error` enums, `E!T`, `fail`, `try`, `catch` | Typed results | A code beside the value |
| `defer`, block/return/error/loop cleanup | Yes | Yes |
| `if`, `while`, `for`, `break`, `continue` | Yes | Yes |
| Selective imports, private declarations and record fields | Yes | Yes |
| Stdin/stdout through `IO` | CLI | Native / Node host |
| Embedded tests | Yes | Yes |
| Public foreign ABI | — | Scalar C ABI / core Wasm exports |

Records can declare `private field: T` to enforce module-owned invariants.
Only the defining module can construct a record with private fields or access
those fields; callers use exported functions while retaining normal whole-value
ownership. Generic specialization preserves the defining module's access rights.
See the [private-field example](../../tests/pass/private-fields.crk).

Types include `bool`, `i32`, `i64`, `u8`, `u32`, `u64`, `usize`, `f32`, `f64`,
`str`, fixed arrays `[N]T`, read-only views `[]T`, buffers `Buffer(T)`, records,
enums, and error unions `E!T` of an error enum `E`. `usize` is explicitly **64-bit on both targets**, not the
host pointer width. Strings are immutable UTF-8 literals; `.len` counts bytes.

### Ownership and cleanup

```crk test
import "base:mem"

fn consume(data: Buffer(u8)) -> usize {
    return data.len
} // data is destroyed here

fn example() -> mem.Error!usize {
    mut heap = system_allocator()
    let original = try buffer(u8, mut heap, 8)
    let duplicate = try clone(mut heap, original)
    return consume(move duplicate)
} // owners are cleaned up on success or error
```

- Scalars, fixed arrays, records, and enums without owners copy by value.
- Buffers and aggregates containing buffers are move-only. `move value` transfers
  the complete binding; `clone(mut heap, buffer)` explicitly duplicates storage and can fail.
- Array/record/enum construction can take moved owners. Partial field/element moves
  are rejected, except for one field of a record that ends there. A `mut` local or an owning field may get another owner; the old one
  is destroyed before the store. Owning buffers support scoped
  read-only element iteration without copying owners.
- Parameters of owning types consume their arguments. Slice parameters borrow;
  mutable parameters require an explicit `mut` call argument.
- A moved or possibly moved binding cannot be used. A branch that leaves on every
  path keeps its moves to itself. An outer owner may be moved in a loop only on a
  path that leaves the loop. Overlapping access is checked by binding identities and inferred view roots.
- A move cannot invalidate an earlier operand, a destination, a borrowed call
  argument, or a pending deferred call.
- Owners are released after their last statically established use, at statement
  boundaries. Live views and deferred uses extend their lifetime. Control-flow
  analysis is conservative; exit cleanup also covers return, `try`, and loop exits.
  Unconsumed expression temporaries are released at the full statement boundary.
  Each `while` condition releases its temporaries after capturing the boolean,
  before the body runs or the loop exits.
- Deferred calls run in reverse registration order before automatic destruction.
  They evaluate their arguments at scope exit, use bindings resolved where they
  were declared, return `void`, and cannot propagate or transfer ownership.

Every call that creates storage names its allocator: `mut heap` after
`mut heap = system_allocator()`, a `mut` arena, or a parameter `allocator: mut Allocator`.

`buffer(T, mut allocator, length) -> mem.Error!Buffer(T)` allocates zero-initialized numeric elements.
`buffer.fill(mut allocator, length, value) -> mem.Error!Buffer(T)` infers the element type and initializes
each element with an independent copy of the value. It supports numeric scalars,
bool, concrete fixed arrays, ordinary records and copyable enums recursively of those types.
Count and value evaluate once, in that order, even for empty or oversized requests;
an error from either operand propagates before allocation. Strings, slices, owning enums,
errors, contexts, generic element types and owning elements remain excluded.
`clone(mut allocator, value)` creates independent backing storage, including nested record/array values.
Try the [record-buffer byte histogram](../../examples/record-buffer.crk).

For admitted copyable elements and finite nested owning records, enums, arrays and buffers,
`buffer.reserve(Item, mut allocator, capacity)` creates a valid
empty collection and `buffer.push(mut items, move item)` transfers one item into
it. A full buffer grows; when there is no memory for that, the push destroys the offered item, returns
`allocation failed` and preserves the existing elements. Cleanup visits only committed
elements. Scalar projections and call-scoped mutable field/inner-buffer arguments
are supported. Cloning owning elements remains excluded. Read-only
iteration and owning-element slices use aliases; their backing storage remains
tied to the original owner.
`buffer.pop(mut items)` returns the last element or returns `buffer empty`, retaining
reserved backing. `buffer.grow(mut items, minimum)` explicitly increases capacity;
allocation failure leaves all existing elements intact. Growth temporarily needs
both old and new backing. Try the [pop and growth example](../../examples/owning-buffer-growth.crk).
Try the [owning chunk collection](../../examples/owning-buffer.crk), and see the
[precise admission and transfer contract](../reference/owning-buffer-test-contract.md).

The allocator has
process/instance lifetime: native storage uses malloc/free; Wasm uses linear-memory
blocks and keeps released ones in lists by size. A deterministic 64 MiB **per-allocation** limit
makes failures testable. This is not a custom scoped allocator API, a total heap
quota, or a sandbox resource limit. Wasm memory is reused, not returned to the host.

`live_allocations()` exposes allocation accounting for tests. Custom allocator
provenance and buffers stored in contexts are intentionally not supported yet.

### Enums and exhaustive matching

```crk test
enum Message { Empty, Count(i32), Bytes(Buffer(u8)) }

fn describe(message: Message) -> i32 {
    match move message {
        Message.Empty { return 0 }
        Message.Count(value) { return value }
        Message.Bytes(bytes) { return bytes.len as i32 }
    }
}
```

Construct values with `Message.Empty`, `Message.Count(42)`, or
`Message.Bytes(move buffer_value)`. Every variant is named in exactly one match
arm. Unit patterns omit parentheses, and one arm may name several of them:
`Message.Empty, Message.Done { ... }`. Payload patterns bind an immutable local,
or use `Message.Bytes(_)` to discard the payload with automatic cleanup.

Enums copy when all their payload types are plain values. If any variant contains
an owner, the entire enum is move-only, including its unit variants. `match move`
consumes a named owning enum and transfers its active payload into the arm. Nested
matches handle nested enums. Equality compares the variant and its active payload.
`match borrow place` inspects a stable enum without consuming it. A final `_`
arm covers the variants not named; guards and match expressions remain unsupported.
`print` rejects enums and other aggregates containing an error union (`E193`),
regardless of the active variant. Match and handle the error before printing its
supported payload. Structural equality has no general constant-cost guarantee.

```sh
./crank run examples/enums.crk --backend wasm
./crank test tests/pass/enums.crk --backend all
```

### Bounded integer compile-time parameters

```crk test
fn prefix(comptime T: Type, comptime N: usize, values: []T) -> []T
where N <= 1024 {
    return values[0..N]
}
```

Call it as `prefix(i32, 3, data)`. Array signatures can use `[N]T` and affine
lengths such as `[2 * N + 1]T`. Requirements are checked at compile time, with
explicit limits on expression size and specialization count. Runtime slice bounds
are still checked. This is a bounded expression language, not arbitrary compile-time
execution; [SPEC.md](../../SPEC.md) defines the limits and proof rules.

```sh
./crank run examples/comptime.crk --backend wasm
./crank test tests/pass/comptime.crk --backend all
```

Scoped borrowed access allows `match borrow value` to inspect an enum without
consuming it, and `for row in rows` to visit owning-buffer elements without copying
them. Aliases are immutable and keep their original root alive and frozen until
scope cleanup completes. Inner copyable buffers can feed read-only slice helpers;
returned views require a read-only slice or `ref` parameter origin. Try the
[length-prefixed row visitor](../../examples/borrowed-visitor.crk), which visits an owning
enum twice before consuming it. See the [borrow contract](../reference/borrowed-access-contract.md).

Concrete generic records and enums use explicit type arguments, for example
`type Box(comptime T: Type) { value: T }` and `Box(i32) {value: 7}`.
Each instance retains ordinary value, ownership and borrow rules. Try the
[generic data example](../../examples/generic-data.crk), which uses numeric and owning
instances of the same templates. See the [supported subset and limits](../reference/generic-data-contract.md).

Generic functions can accept and return these data shapes using explicit
`comptime T: Type` arguments. [core.fixed_buffers](../../core/fixed_buffers.crk) implements
filled fixed buffers and checked copying access in Crank itself. Run the
[importing example](../../examples/generic-functions.crk); see the
[definition and specialization rules](../reference/generic-functions.md).

[core.owned_list](../../core/owned_list.crk) adds library-defined construction, append and
LIFO extraction for admitted copyable and nested owning elements. Append normally doubles full capacity
with checked arithmetic, retrying the exact minimum once if the larger allocation
fails. Repeated fallback can still cause quadratic relocation; reserve known counts.
`buffer.capacity` reads logical buffer capacity without consuming the owner.
Every buffer now carries capacity; legacy constructors expose capacity equal to
length. `move` of a complete copyable local copies and preserves its source.
The [storage example](../../examples/storage-collections.crk) prints `123` and checks
that all allocations are released; see the [operational contract](../reference/operational-contract.md).
The [owning rows example](../../examples/owning-rows.crk) combines owning enum variants,
nested buffers, relocation, borrowed traversal and popped-owner cleanup. Storage
elements have a 64-edge type-height bound; recursive nominal types remain excluded.
The [owned packet reporter](../reports/owned-packet-report.md) parses real binary frames,
visits their owned payloads and consumes them in reverse frame order. Failed append
preserves existing entries and destroys the offered owner once. This library uses
the existing compiler primitives without new syntax or code-generation changes.

[ByteBuilder](../reference/byte-builder.md) builds owned bytes with reserve, append and clear/reuse.
Finishing transfers the initialized bytes into `Buffer(u8)` without copying;
reserved-empty finish releases its backing. The [binary chunk joiner](../../examples/byte-builder-join.crk)
exercises embedded NUL/non-UTF-8 bytes and failure cleanup.
[core.utf8.validate](../reference/utf8.md) checks an existing read-only byte slice without
allocation. The [UTF-8 echo example](../../examples/utf8-echo.crk) preserves valid bytes
exactly and rejects malformed input before echoing it. Validation does not create
an immutable Text type or protect bytes from later mutation.

The [configuration parser](../reports/config-format.md) combines UTF-8 validation,
ByteBuilder decoding and an owned List into a source-library application. It supports
sections and quoted values, reports typed original-byte spans, and rejects duplicate
section/key pairs. Run `./crank run examples/config-arena-report.crk < examples/config/sample.cfg`.
This deliberately small format is not TOML. An index finds
duplicate keys, so the work does not grow with the square of the entries.

### Read-only views without lifetime annotations

```crk test
fn middle(values: []i32) -> []i32 {
    return values[1..3]
}

fn main() {
    mut data = [4]i32 {10, 20, 30, 40}
    let center = middle(data)
    print(center) // output: [20, 30]
    data[0] = 99 // allowed after center's final use
}
```

`view(data)` borrows the entire collection. Ranges are half-open and checked.
The compiler infers **all possible origins** of returned views and prevents their
backing storage from being moved, mutated, or freed while those views are live.
Returning a view into a local array, temporary, or consumed buffer is rejected.
Read-only slice and `ref` parameters can supply returned views, including the
success view of a fallible `E![]T` result. Stored or returned ref-backed
views require an exact-type stable argument place. `core.text.as_bytes(text)`
borrows Text bytes without allocation, including Arena-backed Text. Local views use `let`,
or `mut` when they move on: `mut rest = text[0..]`, then `rest = rest[1..]`. Such a view borrows
all that it is ever set to, and what it shows stays read-only;
stored views and mutable returned views remain unsupported. Admitted owning
elements can also be borrowed as read-only `[]T`, including nested records, enums
and buffers. `core.owned_list.as_slice(T,list)` exposes the initialized prefix
without allocating or transferring elements.

Map/Set shared lookups can return `E!ref T`: a nonowning reference on success or
`KeyNotFound`. The result pins its collection and backing domains, including
before an error wrapper is inspected. Several shared results may coexist;
mutation, removal and relocation remain excluded while they are live. No owning
value is copied. See the [borrowed lookup contract](../reference/borrowed-lookup.md) and
[example](../../examples/borrowed-lookup.crk). Read-only collection traversal is covered
by the [owning-slice contract](../reference/owning-slices.md) and
[example](../../examples/owning-slices.crk).

`core.views` supplies generic `take` and byte-oriented `trim_ascii`. Try:

```sh
./crank run examples/views.crk --backend native
./crank test tests/pass/origins.crk --backend all
```

### Capabilities and I/O

```crk test
import "core:host"
import "core:io"

fn echo() -> io.Error!void using IO {
    mut heap = system_allocator()
    let bytes = try io.read_all(mut heap)
    try io.write_all(bytes)
}

fn main(system: host.Host) -> io.Error!void {
    with IO = host.stdio(system) { try echo() }
}
```

```input
hello
```

```text
hello
```

`IO` is a compiler-provided empty capability type. Input/output intrinsics require
it; missing capability access is a compile-time error. Other contexts are ordinary
user declarations with fields. `using C` becomes a hidden pointer parameter;
`with C = value { ... }` creates a scoped owning context value. Nested contexts
restore the outer binding. Contexts cannot contain heap owners in this version.

Capabilities describe language-level dependencies. They are **not a security
sandbox** for foreign code. The built-in allocator has runtime state, and diagnostic
`print` does not require `IO`; neither is claimed to satisfy the original proposal's
zero-global-state goal.

### Modules and core library

```crk test
// file: math.crk
export fn twice(x: i32) -> i32 { return x * 2 }

// file: main.crk
import math.{twice}
fn main() { print(twice(21)) } // output: 42
```

Imports resolve relative to the importing file. `core.*` additionally resolves to
the bundled core directory. Only exported functions/types/contexts may be imported.
Private declarations get distinct module identities; cycles, missing exports, and
conflicting imports are rejected. Local bindings cannot shadow module symbols.
Use `crank add` for [local directories](local-dependencies.md) and
[Git commits](git-dependencies.md). Only explicit Git operations can fetch
sources. Builds check pinned sources offline. A [local registry](local-registry.md)
stores standalone collections. Select a stable version with a
[constraint](registry-versions.md) and use `--update` to change the pin.

`core.bytes` provides byte analysis; `core.io` provides explicit-capability I/O
wrappers. Fundamental numeric types and allocation intrinsics remain compiler
primitives; they have not been moved into an intrinsic-backed library type system.

### Numeric and evaluation rules

Arguments, operands, and constructor fields evaluate left to right. Compound
assignment captures its original left value before evaluating the right operand.
Boolean operators and `catch` short-circuit. Return values are captured before
cleanup.

Integer arithmetic and casts are checked; indexing is bounds-checked. Integer
division truncates toward zero and remainder has the dividend's sign; a zero
divisor traps in both. `f32` and `f64` arithmetic follows IEEE 754 and never
traps: division by either signed zero gives an infinity, or NaN for `0.0 / 0.0`,
identically on every backend. Non-finite/out-of-range float-to-integer
conversions trap. `f32` rounds at operation boundaries. Numeric
casts use `as`. Out-of-range literals are rejected during compilation.

Native traps terminate the child process; Wasm traps raise a host error. Automatic
cleanup is guaranteed for language control flow and error unions, **not** for traps,
process termination, or host exceptions. The test runner disables child core dumps.

## Freestanding Wasm kernels

Build a heap-free kernel without host imports:

```bash
./crank build examples/freestanding-kernel.crk --target wasm --profile freestanding --wasm-backend direct -o outputs/freestanding-direct
./crank build examples/freestanding-kernel.crk --target wasm --profile freestanding --release -o outputs/freestanding-clang
node runtime/js/wasm-call.mjs outputs/freestanding-direct checksum 12345 100000
```

The profile checks reachable functions and emitted Wasm. `module.profile.json`
records the retained functions and artifact evidence. The default remains hosted.
With `--target native --profile freestanding`, the compiler produces a
relocatable object. The embedding supplies the final link and platform startup.
See the [profile contract](../reference/freestanding.md) and
[kernel benchmark](../../benchmarks/freestanding/README.md).

To fix a Wasm instance's linear memory at two pages (128 KiB), add
`--wasm-memory-pages 2`. The budget includes static data, the reserved stack and
allocator overhead; it is not a total host-memory bound. Budgeted artifacts include
`module.memory.json`. See [fixed-memory behavior](../reference/bounded-memory.md).

The [archived checksum measurements](../../benchmarks/freestanding/results/ad7a5b1/report.md)
include exact raw results. For this kernel, direct Wasm has a smaller artifact and
faster build, but a much slower first call than Clang Wasm; warm performance is
closer. These are workload-specific measurements with warm caches and uncontrolled
activity outside this project.

Valid literal-count shifts now emit inline Wasm while preserving left-shift
overflow traps, including the narrower `u8` bound. Dynamic and invalid counts
retain the generic checked path. The [paired literal-shift comparison](../../benchmarks/freestanding/literal-shifts/results/ce92248/report.md)
measured 590→536 bytes and a 39.922→29.403 ms first-call median for the checksum;
warm median was slightly slower, 2.600→2.710 ms. These measurements establish
neither a general runtime speedup nor a V8 tiering explanation.

## Generated artifacts and ABI

Native builds use [per-module object caching](../internals/native-incremental.md).
Repeated builds in the same output directory reuse matching objects; frontend
checking and linking still run. Runtime benchmarks and incremental build timings
measure different costs.

`build` writes:

- `program`: standalone native executable when the source has `main`.
- `module.so`: native library with exported functions and compiled test entries.
- `module.wasm`: core Wasm with memory and declared entry exports.
- `module.h`: C declarations for public scalar exports.
- `module.json`: export names, symbols, and scalar signatures.
- `module.ir.json`: checked, concrete typed IR with source locations; a file is named from
  the folder of the root file, or as `core:bytes.crk`. Library functions that the program does
  not reach are not in it.
- `module.layouts.json`: internal native64/wasm32 sizes, alignments, and field offsets.
- `module.c`: inspectable generated C.
- `build.json`: the facts of a build, written by `--release` or `--build-facts`. A Wasm build records, under `wasm`, the Clang command
  with its wasm-ld options, or the options of the Direct backend. A hosted native build records the compiler (`git describe`), the Clang
  version, host and target, the compile command and each link command with the hardening
  record, and the SHA-256 of every source module read (`core:` and `base:` included) and
  of every file written. Keys are sorted and it holds no time and no folder, so the same
  compiler, Clang, sources and options write the same bytes anywhere. The inputs also list
  the files of `runtime/c` that the program holds, as `runtime:c_runtime.h`. The make
  rule `module.d` and the link receipt `module.native.json` name real folders and have no
  digest; a debug `module.c` names source folders, so its digest follows them.

For repeated builds in a trusted output directory with a single writer, run
`./crank build examples/word-count.crk --target wasm --wasm-backend direct --release --reuse-direct -o outputs/words`.
Crank checks the source again. A matching `.direct-reuse` receipt lets it skip
lowering and emission when the compiler, options, permissions, lock, imports,
loaded sources and all four output digests match. The receipt is local to this
build directory. Keep it with the outputs you built yourself. It detects
accidental changes and cannot authenticate another writer. Deleting the receipt
forces fresh emission. A compiler profile counts a hit as `direct_artifacts_reused`.

This option covers hosted core modules without WASI, memory limits or
`--no-trap`. A build that discovers an additional formatter input during
emission leaves no new receipt. With `--reproduce-check`, the comparison
build always emits into a fresh directory.

`--emit c` writes only `module.c`, `module.h` and the dependency file `module.d`, and
`--native-artifact static` writes `libmodule.a`, for the build system of another
program: see [calling Crank](calling-crank.md).

`tools/checks/compiler_explorer.py FILE` is an optional check, run by hand and never in
CI: it sends one emitted `module.c` (or a `.crk` file, emitted first) to GCC, Clang, MSVC,
ARM64 and RISC-V compilers on the public Compiler Explorer service and reports pass or
fail with the first errors. It sends the code to an outside service, so use it only on
code that may be shared; `--list-compilers` lists the ids and `--delay` spaces requests.

`--target native|wasm|both` selects targets. For example, `--target native --native-artifact exe`
links only `program`. Use `shared` for `module.so` or `both` for both native binaries.
Explicit `exe` and `both` require `main`. By default, native builds link the shared library
and add the executable when `main` exists. With `--target both`, Wasm is built as well.
The CLI lists the artifacts produced by the current build. Use a fresh output directory
to exclude artifacts from earlier builds. `--release` enables Clang `-O3` for native and `-O2` for Wasm;
fast-math and floating-point contraction stay off.
Hosted native builds are hardened the same way in debug and release, by explicit flags
rather than the compiler's defaults: `-fstack-protector-strong`, position-independent
programs (`-pie`; `-fPIE` objects when only `program` is linked, `-fPIC` otherwise),
`-Wl,-z,relro,-z,now`, `-Wl,-z,noexecstack` and, on aarch64, `-mbranch-protection=standard`.
The defaults are the `Hardening` record in `crank_lang/backends/c/native_build.py`.
A freestanding object takes none of them and keeps `-fno-stack-protector`.
Both modes use Clang; there is no separate fast debug backend. Storage schemas
drive the C declarations and compile-time layout assertions. Native builds currently
require 8-byte pointer size/alignment and the modeled scalar alignments; unsupported
ABIs fail compilation. Wasm uses 4-byte pointers and 64-bit lengths. Layout metadata
is an internal implementation contract, not a public aggregate ABI. Numeric/access
plans, ordered evaluation recipes, and typed cleanup plans now drive C generation;
structured control flow and intrinsic rendering remain in the C backend. Public exports
currently require scalar parameters/results and no ambient capability. Export a
scalar adapter around richer internal functions when needed.

`main` takes no parameters and returns `void`, `i32`, `E!void`, or `E!i32`. Its value
is an exit status, not printed output. The message of an unhandled error is printed
and the exit status is 1. Wasm uses the generated `uni_run` entry and explicit host
imports for output/input. For WASI 0.2 stream processing, use
[`crank run-wasi-filter`](wasi-held-streams.md) with an exported byte
transform. Grant standard streams with `--allow-stdin` and `--allow-stdout`
or supply `--preopen-files IN_DIR INPUT OUT_DIR OUTPUT` for two trusted
directories, an existing regular input and a new output.
This command supports Direct Wasm and Clang Wasm through Wasmtime.

## Choosing execution options

| Requirement | Command or reference |
| --- | --- |
| Run a test on the interpreter, native, Clang Wasm and Direct Wasm | `./crank test tests/pass/dyn-local.crk --backend all` |
| Inspect effects before selecting a task executor | `./crank effects tests/fixtures/task-file-read-branches.crk --target native` |
| Use eligible native read pairs with stable files | [`--threads 2 --parallel-file-reads`](../design/threads-and-task-io.md#t3a-guarded-read-pairs) |
| Bound a wait on an exclusively held FIFO | [`--file-read-deadlines`](../design/threads-and-task-io.md#file-read-deadlines) for one task or add `--threads 2 --parallel-file-reads` for an eligible group |
| Select portable scalar lowering | [`--scalar`](../reference/simd-int.md#native-integer-simd) |
| Use shared Wasm memory for eligible compute tasks | [`run-wasm-workers`](../reference/wasm-workers.md), experimental Clang Wasm and Node only |

[Borrowed trait views](../reference/borrowed-dispatch.md) work on all four
backends without a flag. [C imports](../reference/c-interop.md) and
[allocator providers](../reference/native-provider-runtime.md) require a
native host. See [SPEC.md](../../SPEC.md) for the current contract and
[ROADMAP.md](../../ROADMAP.md) for remaining milestones.
