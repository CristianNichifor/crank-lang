# Implementation decisions and verification

## Current milestone

The timed prototype has been extended into a foundational compiling core. The
interpreter and C backend consume checked, concrete typed IR. Clang emits standalone
native executables, native libraries, and core Wasm. There is no custom fast backend
or self-hosted compiler.

Implemented since the initial prototype:

- Whole-program records, arrays, slice parameters, mutable calls, numeric type
  specialization, capabilities, result values, and cleanup in both compiled targets.
- Move-only numeric buffers; explicit duplication; last-use destruction of owners
  with exit cleanup for early-return and loop-control paths.
- Conservative move/alias validation, including pending argument borrows and active
  assignment destinations.
- Real selective modules, private declarations, import-cycle diagnostics, and bundled
  byte/I/O library modules.
- Explicit `IO` capability, real stdin/stdout, and a multi-file byte-report CLI.
- CLI native/Wasm run modes and compiled embedded tests.
- Generated scalar C ABI header and editor-to-Wasm execution in a browser worker.

## Verification on 2026-12-03

The final `python3 uni.py verify` run passed **252 / 252** conformance cases. The
machine-readable record is `outputs/conformance/report.json`; its elapsed time was
35.53 seconds on this machine. That is test-suite duration, not a compilation-speed
benchmark.

The suite covers:

- Expected static failures: type/access mistakes, missing capabilities, escaping
  slices, recursive value layouts, invalid generic specialization, private imports,
  import cycles, use-after-move, conditional/loop moves, partial moves, deferred moves,
  moving an active assignment destination, and moving a borrowed argument.
- Interpreter/native/Wasm agreement for embedded tests and complete example output,
  with both unoptimized and optimized builds.
- Owning records/arrays, explicit clones, allocation failure, conditional fallback,
  discarded temporaries, loop exits, deferred cleanup, and a later argument failing
  before an owning argument reaches its callee.
- Evaluation order, void error handling, numeric casts, and exact binary I/O.
- Bounds, casts, overflow, and division-by-zero runtime failures.
- AddressSanitizer, UndefinedBehaviorSanitizer, and LeakSanitizer for compiled tests
  and entry points. These ran outside the ptrace-based tool sandbox, which prevents
  LeakSanitizer from working. They were not disabled to obtain a pass.

Additional manual checks:

- A separate C caller includes generated `module.h`, links to `module.so`, and
  verifies `sum_to(100) == 5050` and `square(12) == 144`.
- Browser “Compile & run Wasm” compiles telemetry and executes it successfully.
- Updated browser views example compiles to 13,286-byte Wasm, exits 0, and prints
  `center: [20, 30]` then `updated owner: [10, 99, 30, 40]`.
- Browser compilation of buffers reports the expected value and zero live allocations.
- The prebuilt numeric browser call returns 5050.
- Browser comptime example compiles to 9,776-byte Wasm, exits 0, and prints
  `sum: 60`, `prefix: [10, 20]`, and `width: 3`.
- Browser enum example compiles to 13,370-byte Wasm, exits 0, and prints
  `Message.Count(42)` followed by `length: 3`.
- Python modules pass `py_compile`.

Tests provide evidence for this subset, not a complete safety proof, hostile-code
sandbox guarantee, performance guarantee, or coverage of every interaction.

## Ownership decisions

Fixed arrays and plain records retain value-copy semantics. Values recursively
containing `Buffer(T)` are owners and require explicit moves. Numeric buffers use a
process/instance-lifetime allocator; the native and Wasm runtime implementations
can therefore free them independently of an enclosing user capability scope.

Read-only slices can now be local views or returned from read-only slice parameters.
Origin sets use stable binding identities and fixed-point summaries across recursive
calls. A live view retains all possible backing roots. Mutation, moves, and owner
destruction are prohibited until the final use. No view fields or mutable returned
views are supported; contexts cannot own buffers or supply retained views.

Liveness inserts explicit typed-IR drops at full statement boundaries. Deferred
uses keep resources live through scope exit, including through nested return paths.
Expression temporaries end at their full statement. Cleanup is conservative across
branches and loops, not path-optimal ASAP destruction. Explicit moves are retained.

The expanded suite covers recursive and generic returned views, transitive aliases,
union origins, empty ranges, range traps, views live across loops/deferred calls,
local/temporary/mutable/consumed/value parameter escape rejection, and temporary
cleanup. AddressSanitizer also checks stack-use-after-scope and stack-use-after-return.
Integer comptime parameters now support affine shapes and explicit `where`
requirements. Symbolic forwarding uses exact normalized assumptions or interval
bounds; concrete specializations recheck constraints and types. Expression and
specialization budgets fail with diagnostics. There is no general solver, comptime
interpreter, path-sensitive shape proof, or bounds-check elimination.

New conformance cases include imported mixed type/value generics, equivalent affine
shapes, recursive specialization reuse, runtime constant reads, invalid/unknown
compile-time expressions, shape mismatches, failed requirements, shadowing, and
expression/specialization limits. Three unit tests check conservative interval
proofs against enumerated integer cases, including non-unit coefficient rounding.
The runtime range trap confirms that a constraint on N cannot replace a slice check.

Typed-IR specialization uses a deque and memoizes type/value tuples. Generated names
avoid collisions with source declarations. Frozen type and affine objects are shared
when copying mutable function syntax; mutable nodes remain independent.
Enums and exhaustive statement matches are now implemented. Unit and single-payload
variants have checked constructors and exhaustive, non-duplicated arms. Enums with
any owning payload type are move-only. Matching consumes an owning enum and transfers
its active payload to an immutable arm binding; non-owning enums copy by value.
Checked matches lower to ordinary branches and local bindings before ownership,
origin, liveness, and destruction passes. C uses a tag plus union, reading and
releasing only the active payload. Tag zero is internal moved-from storage.

New cases cover nested owners, imported enums, generic matches, active-payload
structural equality, single-unit and empty arms, evaluation exactly once, immutable
payloads, error propagation during construction, match-arm defers, loop exits,
shadowed bindings, and returned view origins. Review identified and fixed two
consistency gaps: unprintable error-containing enum types now reject with E193;
views of owning element types now reject with E122 rather than implying ownership
transfer. Numeric buffer views remain supported. There is no borrowed matching,
generic enum declaration, recursive value layout, or external enum ABI guarantee.
Next: explicit backend layouts and operations; see `ROADMAP.md`.

## Local performance measurements

`benchmark.py` records medians for 15 frontend runs, 3 builds per mode, and 9 native
checksum executions. Reports/artifacts are under `outputs/benchmarks/before-origins`
and `outputs/benchmarks/after-origins-serial`. Builds emit native executable/library
and Wasm; these are tiny workloads, not compiler scaling or cross-language results.

| Measurement | Before | After |
| --- | ---: | ---: |
| Telemetry frontend + lowering | 5.32 ms | 7.27 ms |
| Checksum frontend + lowering | 2.01 ms | 2.29 ms |
| Telemetry debug build | 213.75 ms | 249.21 ms |
| Checksum debug build | 187.41 ms | 212.99 ms |
| Checksum native debug workload | 17.69 ms | 17.92 ms |
| Checksum native optimized workload | 0.88 ms | 0.82 ms |

New binding/origin/liveness analyses add frontend overhead. Runtime measurements
are close and noisy: no general speed improvement is claimed. Read-only calls now
pass descriptors to caller storage instead of copying array elements. The optimized
checksum Wasm code section shrank from 723 to 719 bytes; total Wasm grew from 9,927
to 14,554 bytes because custom sections (including debug metadata) grew from 9,127
to 13,758 bytes. Builds currently retain `-g` even when optimized. Artifact paths
also affect debug metadata size. The earlier concurrent `after-origins` run is kept
for transparency but the serial run above is the comparison used here.

## Integer comptime measurement follow-up

The benchmark now accepts `--target wasm`, `native`, or `both` and records its
selection in the report. The final Wasm-only run is
`outputs/benchmarks/after-comptime-final-wasm/report.json`:

| Workload | Frontend + lowering | Wasm debug build | Wasm optimized build |
| --- | ---: | ---: | ---: |
| telemetry | 7.20 ms | 72.50 ms | 97.63 ms |
| checksum | 2.29 ms | 58.36 ms | 95.89 ms |

These build timings include emission, artifact writes, Clang and linking; they do
not isolate subprocess/compiler time. Earlier tables above used combined targets
and cannot be directly compared with this Wasm-only run. Machine timing varied
substantially during this session; no general speedup is claimed. Profiling located
repeated deep copies of immutable types in specialization; sharing them preserves
the checked mutable syntax while avoiding that unnecessary allocation work.

## Workspace status

The project now has a local Git repository on `dev`, initialized at the user's
request for checkpoint commits. It uses the existing work identity and SSH signing
configuration. No remote was created, no existing product repository was modified,
no deployment occurred, and no desktop/system configuration changed. Generated files and sanitizer binaries live under ignored
`outputs/`. The loopback playground can be stopped with Ctrl+C in its server session.
