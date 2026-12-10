# Fast compiler: reaching C/Go-class build times

Decision record, 2026-12-10. It compares four ways to cut build time and
recommends one.

## Where build time goes today

All numbers below were measured once on a heavily loaded 16-core laptop
(load average 11.6 at measurement time, Python 3.14.0); treat them as
order-of-magnitude evidence, not benchmarks. Unmeasured numbers are labelled
**estimate**. `$S` is a scratch directory; artifacts were written under
`/tmp/claude-1000/s/531239800460/scratchpad/fcp/` and are reproducible with
the commands shown.

| Quantity | Value | Command (artifact) |
| --- | ---: | --- |
| Python interpreter start (`python3 -c pass`) | 18-30 ms (5 runs) | `python3 -c pass` timed with `date +%s%N` (`$S/startup.txt`) |
| Top-level import time of a Direct Wasm build | 121 ms | `python3 -X importtime uni.py build examples/expression-evaluator.uni --target wasm --wasm-backend direct -o $S/out-direct3` (`$S/importtime-build-direct.txt`, sum of top-level cumulative column) |
| Project modules imported by that build | 31 modules, 13,898 lines | `python3 $S/mods.py $S/out-direct4` (`$S/imported-modules.txt`) |
| Direct Wasm build wall time, 100-line program | 172-421 ms (4 runs) | `python3 uni.py build examples/expression-evaluator.uni --target wasm --wasm-backend direct -o $S/out-dN` (`$S/wall.txt`, `$S/ref/results.txt`) |
| Native exe build wall time, same program | 374 ms (1 run) | `python3 uni.py build examples/expression-evaluator.uni --target native --native-artifact exe -o $S/out-native2` (`$S/wall.txt`) |
| Reference: `clang -O0 hello.c` compile+link | 126-155 ms (3 runs) | `$S/ref/results.txt` |
| Reference: `go build` after a one-line edit | 316-644 ms (3 runs) | `$S/ref/results.txt` |

Phase profile (`UNI_COMPILER_PROFILE=$S/prof-<target>.json python3 uni.py build examples/expression-evaluator.uni ...`;
inclusive milliseconds, phases nest, so `lower` contains the analyses listed
under it):

| Phase | Direct Wasm (`$S/prof-direct.json`, cold first run) | Native (`$S/prof-native.json`) |
| --- | ---: | ---: |
| whole invocation (excludes interpreter start) | 241.4 | 287.8 |
| resolution (includes parse) | 8.1 | 3.7 |
| parse | 6.7 | 2.5 |
| checking | 14.8 | 2.4 |
| lower (includes specialization, ownership, liveness, origins, provenance, drops, IR verification) | 53.8 | 12.8 |
| emission (Direct Wasm / C) | 64.8 | 6.8 |
| native objects: include scan | | 31.1 |
| native objects: clang compilation (3 objects) | | 89.2 |
| link | | 39.9 |

The emitted `module.c` is 53,452 bytes for a 100-line source and the build also
writes a 282,547-byte `module.ir.json` (`ls -la $S/out-native2`).

Reading these together:

1. **Python process floor.** Interpreter start plus imports is roughly
   140-150 ms on every build before any Crank source is read. This matches the
   `perf/compile-speed` findings (23 ms start, 115-130 ms import; ba70e56
   and its two parents trim a part of the import cost).
2. **Python throughput.** Front and middle end cost 20-120 ms for a
   100-line program. That scales with program size, so large programs will
   take seconds regardless of start-up tricks.
3. **Native floor is clang, not Python.** Include scan, three clang
   compiles and the link cost about 160 ms for the native exe. No choice of
   compiler implementation language removes that; only less or cached C work
   does.

"C/Go-class" here means: a 100-line program builds to Direct Wasm in well
under 50 ms and to a native executable in about the time of
`clang -O0 hello.c` (130-150 ms measured above), and a 10,000-line program
builds in under 1 s (**estimate** of what C and Go compilers do on this
machine; not measured).

## What `selfhost/` already covers

- `selfhost/lexer.uni` (120 lines): bounded (1 MiB) ASCII lexer with the same
  lossless token categories and matching order as `frontend.lex`, byte
  offsets and line/column. Unicode input is rejected (E001).
  Oracle: `tests/test_selfhost_lexer.py` (3 tests) compares it with
  `frontend.lex`. See [SELFHOST-LEXER.md](SELFHOST-LEXER.md).
- `selfhost/parser.uni` (472 lines): bounded parser for a scalar subset: `fn`
  with scalar parameters/returns, immutable `let`, `return`, number/boolean
  literals, names, named calls, parentheses, unary and binary operators with
  the frontend's precedence. Flat `List(Node)`/`List(usize)` AST, first
  error only, E900 for any unsupported construct. Oracle:
  `tests/test_selfhost_parser.py` (5 tests). See
  [SELFHOST-PARSER.md](SELFHOST-PARSER.md).
- Drivers `selfhost/driver.uni` and `selfhost/parser-driver.uni` print a
  stable text protocol and assert zero live allocations at exit.

Not covered: structs, enums, generics, traits, modules/imports, mutation,
loops, `if`, `try`, capabilities, the type checker, the ownership,
liveness, origin and arena analyses, IR, lowering, and both emitters. In
compiler terms the self-hosted part is under 5% of the 13,898 imported lines.
It runs today only under the interpreter (`uni.py run`); it has not been
timed as a native build.

## Options

Estimates assume the 100-line `expression-evaluator.uni` above.

### A. Persistent compile server

Keep one warm Python process (CLI connects over a Unix socket) holding
imported modules and the existing `SemanticSession` (#15, verified hits reuse
discovery).

- Build time (**estimate**): Direct Wasm 40-130 ms warm (the phase total minus
  the ~140 ms process floor), less on semantic-reuse hits; native still
  160+ ms (clang floor). Cold builds unchanged.
- Covers: the process floor only. Python throughput (point 2) remains, so
  large programs stay slow.
- Risks: stale state across edits (mitigated by existing receipts and source
  hashes, but every cache becomes a correctness surface), process lifecycle
  and crash recovery, socket permissions, memory growth in a long-lived
  process, different behaviour between CI (cold) and developer (warm).
- Effort (**estimate**): 1-2 weeks.

### B. Precompiled Python snapshot

Ship the compiler as frozen modules (CPython freeze / custom launcher), a
zipapp with optimized bytecode, or compile hot modules with mypyc/Nuitka.

- Build time (**estimate**): imports 121 ms to 40-70 ms, since the cost is
  executing module bodies (dataclass creation, `typing`, `re` compiles),
  not reading `.pyc`; mypyc on hot passes might give 2-4x on phases.
  Direct Wasm 100-250 ms.
- Covers: part of the floor, part of the throughput. CPython 3.14 has no
  general heap snapshot/restore, so start-up cannot go to zero.
- Risks: packaging per platform and per Python version, mypyc restrictions
  on dynamic code and semantic differences, debugging compiled modules, a
  second build system for the compiler itself.
- Effort (**estimate**): 2-4 weeks; does not reach the target.

### C. Rewrite in another language (Rust, Go, Zig or C)

- Build time (**estimate**): 2-10 ms for front, middle and Direct Wasm on 100
  lines; native bounded by clang (~130-160 ms).
- Covers: floor and throughput.
- Risks: two compilers kept in parity for months, language changes landing
  twice, a large one-off port (13.9k lines in the build path, 34.8k Python
  lines in the repository including tools), and the result is thrown away if
  the language later self-hosts. It does not exercise Crank on a large
  program.
- Effort (**estimate**): 4-8 months.

### D. Self-host the compiler in Crank

Write the compiler in Crank, compiled natively by the Python compiler
(stage 0), starting from `selfhost/lexer.uni` and `selfhost/parser.uni`.

- Build time (**estimate**): close to option C; Crank native runs at
  0.93-1.59x of C on the ROADMAP benchmark table, with the allocation-heavy
  programs (binary-trees 1.23x, word-count 1.59x) closest to compiler work.
  Direct Wasm 3-15 ms on 100 lines; native bounded by clang.
- Covers: floor and throughput, and the compiler becomes the largest Crank
  program, which tests the language, allocators and four backends at scale.
- Risks: largest scope; the Python compiler must stay as stage 0 and oracle;
  language gaps surface while writing the compiler (symbol tables, string
  interning, tagged unions) and pull language work forward; two front ends
  diverge unless every slice has a differential oracle; compiler speed
  depends on Crank codegen quality for pointer-heavy code.
- Effort (**estimate**): 6-12 months to full coverage, but each slice below
  ships on its own.

## Recommendation: D, self-host in Crank, by vertical language subsets

Only C and D remove both the process floor and the throughput problem; D
gets the same build-time class as C without a throw-away port, and the
existing `selfhost/` lexer and parser are its first slices. A and B are not
pursued: they cannot reach the target for cold or large builds, and each
cache or packaging layer is extra correctness surface that D later deletes.

Shape: grow **vertical** slices (parse, check, lower and emit Direct Wasm for
a language subset) rather than horizontal ones (all of parsing, then all of
checking). A horizontal slice must hand its result back to Python, which
keeps the process floor and adds a serialization cost, so it gives no
measured speedup until the end. A vertical slice is a complete compiler for
its subset. The CLI runs the Crank compiler first and falls back to the
Python compiler when it reports E900 (unsupported construct), which the
self-hosted parser already returns.

Constraints every slice follows: the owner's failure rule (`try` at each
fallible line, no sticky errors), explicit allocator arguments, qualified
calls, and new modules laid out to map onto `core:crank/{lexer,parser,ast}`
(existing `selfhost/` and `core/` files are not moved while the queued
branches merge).

Native C-class times additionally need the C side cut, independent of the
compiler language (ROADMAP Next action 6): cache the include scan (31 ms),
precompile the runtime headers or ship the runtime as a prebuilt object, and
shrink the emitted C (53 KB for 100 lines). This track runs in parallel.

### Slices and exits

Every exit is measured with the stated command; build-time claims use the
compiler profile or executed instruction counts, not single wall-clock runs.

| Slice | Scope | Exit (measurable) |
| --- | --- | --- |
| S0 | Build `selfhost/parser-driver.uni` natively and compare it with `frontend` parsing on a generated 1 MiB scalar-subset file | identical output to the `tests/test_selfhost_parser.py` oracle; native executed instructions (`native_instruction_profile.py`) and the `parse` phase of `UNI_COMPILER_PROFILE` recorded; if the native parse is not at least 20x faster than the Python `parse` phase, stop and reassess D |
| S1 | Scalar subset end to end: checker and Direct Wasm emitter for what `parser.uni` accepts; `uni.py build --wasm-backend direct` tries the Crank compiler first, falls back on E900 | byte-identical `.wasm` against the Python Direct Wasm emitter on every scalar-subset program in `tests/` and `examples/`; differential run on all four backends unchanged; Direct Wasm build of a scalar program under 20 ms wall (median of 5) |
| S2 | `if`, loops, `mut` locals, `try` and `!` results | same byte-identical and differential exits on the widened subset; fallback rate on `examples/` reported per slice |
| S3 | structs, enums, `str`/slices, owned lists, ownership and cleanup analyses | ownership/lifetime sanitizer suite and E-code diagnostics identical to Python on the rejection corpus (`examples/invalid`) |
| S4 | modules/imports (collection roots), generics, traits | `examples/compiler-workload` compiles through the Crank compiler with zero fallbacks; build under 100 ms (Direct Wasm) |
| S5 | C emitter in Crank | byte-identical emitted C; native build time equals clang plus link plus under 10 ms |
| S6 | Bootstrap: the Crank compiler compiles itself; Python compiler kept as oracle in CI only | stage-1 and stage-2 compiler binaries are byte-identical |

S0 result (2026-12-10): go, after one round of ordinary Crank tuning.
`python3 selfhost_s0.py OUT all` builds both drivers with `--release`. Input
is a generated 432,881-byte scalar file (the parser's 65536-node budget caps it
below 1 MiB); the native tree equals the oracle. The first measurement was
borderline: lex plus parse (`selfhost/parse-count-driver.uni`) executed
124.9M instructions, 19.3x-21.3x fewer than `Parser(source).program()`.
Keyword matching (`is_text`, ~26%) re-packed the token spelling on every
test, and the lexer probed twelve operator pairs through a helper for every
non-trivia token. The lexer now stores a packed code for short identifier and
operator spellings (`Token.text_code`), so a keyword test is one comparison,
and it dispatches operator pairs on the next byte. Lex plus parse now executes
70.5M instructions against 2408M (Python 3.14.0) and 2678M (Python 3.14.7) for
the Python parse, import baseline subtracted: 34.1x-38.0x (`icounts.json` of
each run). Wall time on a loaded machine is about 35x for both. The full
`parser-driver.uni` executes 390.2M, 82% of it in text output. On
`examples/` and `tests/pass/`, 144 of 148 files hit the E900 subset
boundary, 3 stop at E001 (non-ASCII), and 1 syntax error matches the oracle.

S1 progress (2026-12-10, local branch `feat/selfhost-s1`, not yet run in CI):
`selfhost/checker.uni` checks what `parser.uni` accepts and reports E101,
E103, E104, E105, E108 and E130 at the Python checker's tokens and in its
order; intrinsic calls and radix or suffixed literals report E900 so the
caller falls back. It also records each node's resolved type, with
context-typed literals, for the emitter. `selfhost/wasm_binary.uni` ports
`wasm_binary.Module` and `selfhost/wasm_numeric.uni` ports the checked
arithmetic and comparison helpers and `inline`. Smoke evidence: two
programs through `checker-driver.uni` gave the same codes and line:column as
`uni.py check`; `wasm-numeric-driver.uni` printed all 76 helpers
identical to `wasm_numeric.py` (920 lines). The full tests
(`tests/test_selfhost_checker.py`, `tests/test_selfhost_wasm_numeric.py`)
have not run.

S1 emitter (branch `feat/selfhost-s1-emit`): `selfhost/emit.uni` ports
`FunctionEmitter` for the parser's scalar subset (let, return, literals,
names, calls, unary and binary operators): operand slots (`numeric_local`,
`numeric_operands` with re-readable operands), range facts that pick
unchecked `add`/`sub`/`mul` (`value_range`, `exact`), call-count sums and
float literals. `selfhost/wasm_inline.uni` ports `inline_calls` (single-site
and leaf expansion, argument forwarding, pooled leaf locals, dead-function
detection), `selfhost/wasm_passes.uni` ports `flatten_or`, `mask_tests` and
`tee_pairs`, and `selfhost/emit_module.uni` assembles the module with the
`uni_run` export. `selfhost/emit-driver.uni` reads a program on stdin and
writes the `.wasm` to stdout (exit 2: rejected, 3: construct not ported).

Range bounds are a sign and a u64 magnitude that saturate to an infinity
where Python's unbounded integers leave every type, so no unchecked-op
decision differs (no i128 needed). Remaining limits make a program
unsupported (driver exit 3), never different: float literals are converted
only when they reduce to p / 10**k with p < 2**64 and k <= 18, and a `main`
with parameters is left to the Python emitter's W001. Functions holding a
loop are never inlined (the subset has no loops).

Evidence (smoke, not the test suite): six programs covering single-site
inlining, checked i64 `/` and `%`, u32 comparisons with `and`/`or`, i32
negation, u64/u8 leaf inlining with a void `main`, a mask test, f32/f64
literals including `-0.0` and `2.5e-3`, a call-count sum and u64/usize
ranges above 2**63 gave modules byte-identical to `uni.py build --target
wasm --wasm-backend direct` (`cmp`, 86-369 bytes each). The random-program
script `tests/selfhost_emit_fuzz.py` gave 60/60 identical (seed 3) with the
final driver; earlier driver builds gave 30/30 (seed 1) and 100/100 (seed 2).
`python3 -m unittest tests.test_selfhost_emit` (the fixed programs) passed
in 6.1 s; the rest of the test suite has not run on this branch.

End-to-end measurement (branch `feat/selfhost-s2`, 2026-12-10, one run, not
a gate): `python3 selfhost_e2e.py OUT all` builds `selfhost/emit-driver.uni`
(lex, parse, check, emit) with `--release` and compiles a generated
339,435-byte S1-subset file (4,166 functions from the S0 forms plus a `main`)
both ways. The modules were byte-identical (70 bytes each: `main` calls
nothing, so dead-function removal leaves one function on both sides). User
instructions (`native_instruction_profile.py`): native driver 846,672,238;
`python3 uni.py build --target wasm --wasm-backend direct` 14,765,504,804
whole process, 17.4x; minus Python startup (`uni.py --help`, 297,517,400),
14,467,987,404, 17.1x. Artifact: `OUT/e2e-icounts.json`.

S2 progress (branch `feat/selfhost-s2`, local, untested beyond the smoke runs
below): the parser accepts `mut` bindings, assignment (`=`, `+=`, `-=`,
`*=`, `/=` to a name), `if`/`else`/`else if`, `while`, `break` and
`continue`; `for` stays a fallback, since it iterates arrays and slices (the
language has no integer ranges) and belongs to S3. The checker scopes
bindings per block and reports E900 (fall back) instead of guessing an E-code
for assignment to anything but a `mut` local, non-bool conditions, shadowing
inside nested blocks and a missing return when the body holds a branch or
loop. The emitter ports `statement` for `if`, `while` (constant-true
condition without the exit test), `break`/`continue` label depths, plain and
compound assignment (`plan_assignment`'s snapshot, evaluate, combine,
store), `branch_range` narrowing inside an `if` and `learn_range` after
an `if` that ends in `return` (ported after the smoke runs; not yet run).
Not ported, so the driver exits 3: the inliner's hot loop leaf rule (any
caller of a call-free loop of at most 192 bytes). `tests/selfhost_emit_fuzz.py --loops` adds mut
counters, `while` with `if`/`else`, compound assignment and `break`; the
parser oracle in `tests/test_selfhost_parser.py` covers the new nodes.
Evidence: two smoke programs (a fuzz program with `--loops`, seed 7; a
program with `branch_range` narrowing on a let and a parameter plus
`continue`) gave byte-identical modules (`cmp`, 738 bytes for the first); a
third with an `as` cast fell back (exit 3) as expected. The fuzz script, the unit tests and the parser
oracle have not run on this branch.

The remaining native cost is partly Crank's own code generation, not the
parser's algorithm, and is worth fixing in the compiler. In the emitted C, every `source[pos]`
is a bounds-checked `uni_index` even directly after a `pos < source.len`
guard; loop counters bounded by a length still use overflow-checked
`uni_checked_usize_add`; small `static inline` predicates stayed out of line
(`has` alone drew 12% of instruction samples before it was removed);
`let token = tokens[index]` copies the whole record to read one field; and
failure paths emit unreachable release code after `return`. Lexing is still
about 41% of instruction samples, ~66 instructions per source byte.

Relation to the ROADMAP: phase 6 (self-hosting) lists phases 3-5 as its
entry. S1-S3 need only phase 3 (strings and interning, file I/O, collections);
concurrency (phase 4) and WASI (phase 5) are not on the compiler's path. The
recommendation is to make phase 3 the only entry condition for phase 6 and to
run S0 now, since it needs no new library work.

Order of work: S0 is a one-day go/no-go on the premise that Crank native code
is fast enough; run it before committing to S1. The C-side track (include-scan
cache, prebuilt runtime, smaller C) can start at once and does not depend on
any slice.
