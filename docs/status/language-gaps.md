# Language gaps: what Crank lacks to be a production systems language

Status: inventory and design index, 2026-12-10; rows refreshed 2026-12-11
against `origin/dev` at 6430d82b (merges #121, #122, #125-#141). Checklist and lanes: [docs/status/completeness.md](completeness.md).
Design only; no code changes. Every statement about current behaviour cites
`file:line` at the 2026-12-10 base 3db5a65 unless a PR number, a branch or
"2026-12-11" is named; rows refreshed on 2026-12-11 cite the PR that changed
them and the SPEC.md section or code symbol that shows it.

This document does three things:

1. lists every gap by area, with its current state, the design that covers
   it and its priority against the phases in [ROADMAP.md](../../ROADMAP.md);
2. flags the gaps **no design covers** (section 4) and decides rules for
   them, so each can be sliced without a further design round;
3. gives one recommended order across all designs (section 8).

It does not restate the designs in flight. Where one exists, the row points
at it and records only what this inventory needs from it.

## 1. Goals

A gap is listed only if closing it serves one of Crank's goals:

- **Performance beating C, Rust, Go and Zig**, measured by executed
  instruction counts under the count gate (ROADMAP.md:34-36).
- **Safety**: checked semantics, no raw address in safe code
  (docs/design/design-order.md lock 1, branch `docs/design-order`).
- **Zero cost when unused**: a feature changes no count in a program that
  does not use it (ROADMAP.md:57-60).
- **Explicit allocators and capabilities**: passed as arguments, no implicit
  context (owner decision, module layout 2026-12-10).
- **One failure rule**: every fallible operation is `try` at the line where
  it can fail; nothing fails later or stickily (owner decision; evidence
  cited by the owner: `perf/slab-reserve-proof` d70cb4f).
- **Qualified calls**: `module.function(value)`, never `value.method()`
  (E295 is reserved for the rejected form, docs/design/design-order.md section 3).
- **No hidden intent in naming**.

Non-goals: features whose only argument is that another language has them
(inheritance, exceptions, garbage collection, implicit conversions, operator
overloading; the last is decision D1-1 in docs/design/design-order.md section 5).

## 2. How to read the tables

**Design** column:

| Mark | Meaning |
| --- | --- |
| a branch name | design or implementation exists on that branch of `origin` |
| *in flight* | named by the owner as being designed now; no branch on `origin` when this was written (`git ls-remote --heads origin 'docs/*'`, 19:53 CET). On 2026-12-11 `git ls-remote --heads origin` lists a branch for every former mark except packages / tooling beyond `docs/tooling-design`; each row now names it or the PR that merged it. Branches stay on `origin` after a squash merge, so a branch name alone does not mean unmerged |
| **NONE** | no design covers it; decided in section 4 |

**Priority** column, tied to the ROADMAP phase table (ROADMAP.md:62-68):

| Mark | Meaning |
| --- | --- |
| En | must land before phase n can **enter** |
| Xn | required for phase n to **exit** |
| R | required before the first numbered release (docs/guides/versioning.md:12) or the 1.0 compatibility policy (docs/guides/versioning.md:27) |
| L | later; not on any phase's path |

## 3. Inventory by area

### 3.1 Types

| Gap | Today | Design | Priority |
| --- | --- | --- | --- |
| `Option(ref T)` is rejected | `core:option` gives one `Option(T)` for copyable and owning `T` and for read-only views (`Option([]u8)`, docs/reference/stored-views.md), and `map.find` returns it; a borrowed payload is E130 | **NONE** | E3 |
| No recursive or linked data in safe code | "Value-recursive record and enum layouts are rejected" (SPEC.md:65) | `docs/design-handles` (`Slab`/`Id`, `Pool`/`Handle`, `Box`); `feat/slab-ids`, `feat/slab-language` | X3 (binary-trees, ROADMAP.md:51-52) |
| Views are stored only in records that borrow from named bindings; not in mutable bindings, buffers, enum or error payloads | Addressed in part by #122 (stored views slices 1-2) and #129: view fields borrowed from named slice or array bindings and pinned while the record lives (SPEC.md:118-121, docs/reference/stored-views.md), disjoint subslices of one root in one call, mut view records tied to one `mut []T` parameter, view fields in generic records, and `![]T` results rooted at a parameter (SPEC.md:180-182). Still rejected: mutable bindings (E170), stored slices in buffers, enum payloads and error payloads (SPEC.md:178, 479) | `docs/reference/stored-views.md`; `docs/design-handles` section 4; `feat/stored-views` | X3 for the remainder |
| Enum variants with named fields | met: `Rect { w: i32, h: i32 }`, field patterns in arms (SPEC.md "Named fields", `tests/pass/variant-fields.crk`) | 4.3 rules 2-3 | X3 |
| No tuples, no multiple return values | `type` production has no tuple form (SPEC.md:32-33) | **NONE** (4.3) | X3 |
| Type aliases exist; no distinct (newtype) types | `type Name = Existing` is a transparent alias (#141 and earlier; SPEC.md "Constants and type aliases", E709; `tests/pass/const-alias.crk`). Distinct types are still records with one private field; `keypolicy` is the one nominal wrapper | aliases: 4.4 (met). Distinct types: `docs/design/distinct-types-design.md` (proposal) | aliases met; distinct types E3 (3.15) |
| Narrow integers are incomplete | `i8`, `i16`, `u16` work on every backend (SPEC.md, "Integer types"), also as C record fields and in `int.*`; no C call (E210) | `docs/design/small-integers-design.md`, slice 4 | X5 (C layouts need them) |
| `usize` is 64 bits on every target | SPEC.md:599; native needs 8-byte pointers (SPEC.md:562) | **NONE** (4.7) | R |
| Untagged unions, bit fields, packed and aligned layouts | not in grammar (SPEC.md:13-48) | `docs/design-interop` section 1 (`extern "C" type`), C layer only | X5 |
| No alignment control for Crank-layout records (cache-line isolation between tasks) | C-layout records only, declaration order, never reordered (docs/design/interop-design.md:108-121, E213); no packed form is planned, since a misaligned field is the hazard docs/design/atomics-design.md A2 rules out | **NONE**; with the parallel slices (docs/design/concurrency-design.md C4) | L |
| One context per function | SPEC.md:516 | X1 in docs/design/design-order.md (reserved E270-E279), no document | L: the module-layout decision passes allocators and capabilities as arguments, so X1 is no longer on any path (question Q1) |

### 3.2 Generics

| Gap | Today | Design | Priority |
| --- | --- | --- | --- |
| Type parameters have no bounds; type-dependent operations are checked only after substitution | Addressed by #85 (SPEC.md:1478 Static traits: `trait`, `impl`, `where T: Ord`); `core.sort` (#128) is the first library written on a bound (`core/sort.crk`, `where T: Ord`), which meets the generic-sort entry condition | `docs/design-traits` section 2; `feat/traits-1`, `feat/traits-2` | E3 (met for sort) |
| Function values and closures: dynamic dispatch and trait-object calls remain | Function values, non-escaping closures and escaping `own fn` closures built with `closure_in` landed in #121 (SPEC.md:1111-1230, docs/design/closures-design.md) | `docs/design-traits` section 3; `feat/closures-s1b`, `feat/closures-env-ptr` (merged by #121) | X3 (met for function values) |
| No dynamic dispatch | same | `docs/design-traits` (`dyn`, lock 3) | L |
| Hard limit of 256 function specializations and 256 data instances per compilation | SPEC.md:97-98, SPEC.md:769 | D1-4: specialise always, revisit with counts | X6 (the self-hosted compiler is the first program that can hit it) |
| No compile-time evaluation beyond affine integer forms and constants | Module constants landed: `const NAME: T = expression` over integers and `bool`, folded with checked semantics, usable as array lengths, plus constant text, records, enum values and arrays as static tables (SPEC.md "Constants and type aliases", E705-E708; `tests/pass/const-export`, `tests/pass/const-shadow`). "general compile-time execution are not accepted" (SPEC.md:86-87). Re-checked 2026-12-11 against a Jai `#run` proposal: FFI wrappers are covered by `bindgen` (docs/design/interop-design.md section 1.7), serializers by trait `= derive` (SPEC.md:1632), policy checks by capability effects (docs/design/capability-effects-design.md); docs/design/tooling-design.md:122 keeps "a build never runs project code" | 4.2 (constants met) | constants met; L for general evaluation |
| No generic constraints over values except `where` intervals | SPEC.md:88-94 | none needed; recorded limit | L |

### 3.3 Memory

| Gap | Today | Design | Priority |
| --- | --- | --- | --- |
| No total memory bound for the user | `--memory-limit <bytes>` on `run`, `test` and `build` (SPEC.md:712-739), merged by #116 on 2026-12-11; `--wasm-memory-pages` stays as an alias that prints a note. SPEC.md:710 still says there is no user allocator interface | `docs/memory-design` (D4-D5); `feat/memory-limit` (merged by #116) | X2 (met for the bound; allocator interface open) |
| Allocator is implicit for `buffer`, `buffer_fill`, `buffer_reserve`, `clone` | SPEC.md:520-522 | `docs/memory-design` D3 (explicit allocator arguments) | X2 |
| Fixed 64 MiB per-allocation ceiling | SPEC.md:522 | `docs/memory-design` (bound comes from the profile) | X2 |
| Arena cannot be returned, transferred or contained | SPEC.md:817-818 | `docs/memory-design`; `docs/design-handles` section 4 | X3 |
| No stack-depth bound or stack-overflow guarantee | array limit "not a total layout or stack-space guarantee" (SPEC.md:84) | **NONE** (4.6) | R |
| No specified memory model for `unsafe` (aliasing, provenance, uninitialised memory) | Partly implemented by #122: `base:c` pointers, nullable pointers, C-layout records and callbacks (SPEC.md:1045-1110, E371-E377), raw-pointer lowering, `ptr.from_address` and volatile access for freestanding builds. SPEC.md has no written memory model for aliasing or provenance of those pointers | `docs/design/unsafe-model-design.md`, `docs/status/kernel-suitability.md`; `feat/unsafe-u5`, `feat/unsafe-extern-2`, `feat/kernel-k4` (merged by #122); `docs/design-interop` section 2 | E5 (model text still open) |
| No reference counting, no shared ownership | lock 1 forbids counts | decided: none | not a gap |

### 3.4 Errors

| Gap | Today | Design | Priority |
| --- | --- | --- | --- |
| Errors are untyped strings; callers cannot tell them apart | "`!T` is either a T or an immutable UTF-8 string error" (SPEC.md:504) | `docs/typed-errors-design` (E310-E319) | E3 (before D3.2 fixes the error table, docs/design/design-order.md section 4 row 11) |
| No error context or source location on propagation | `try` propagates the value unchanged (SPEC.md:505) | `docs/typed-errors-design` | X3 |
| Traps abort and skip cleanup and defers; no hook | SPEC.md:403-405 | **NONE** (4.6) | R |
| Sticky or deferred failure | withdrawn (E280-E289, docs/design/design-order.md section 3) | decided: one failure rule | not a gap |

### 3.5 Control flow

| Gap | Today | Design | Priority |
| --- | --- | --- | --- |
| `match` is a statement; no guards or match expression (both refused, 4.1 rules 4-5) | Wildcard arm, integer and `bool` literal arms, inclusive ranges and one level of nested variant patterns landed (SPEC.md "Enums and exhaustive matching": `match-arm`, E700-E704; `tests/pass/match-wildcard-literals.crk`, `tests/pass/match-nested.crk`, `tests/pass/match-wildcard-owner.crk`); #141 qualifies patterns | 4.1 (G1, G2 met) | met |
| `if` is a statement; no expression form | SPEC.md:39 | **NONE** (4.1) | L |
| Labelled `break`/`continue` exist | `label: while`/`label: for`, `break label`, `continue label` (SPEC.md "Labelled loops"; E109, E113, E114; `tests/pass/labelled-loops.crk`) | SPEC.md "Labelled loops"; taken as a G-slice per Q2 | met |
| `for` over built-in sequences, library iterators and integer ranges (`for i in a..b`); no ranges as values | #122 (`feat/generic-for-mut`) added generic and `mut` iteration, mut returns and place functions (`base/iter.crk`, `core/code_points.crk`; docs/reference/iteration.md); #133 binds read-only buffer loops over plain records in place. "Owning-element iteration is limited" (SPEC.md:178) | `docs/reference/iteration.md`; `feat/iteration`, `feat/generic-for-mut` (merged by #122) | X3 (library iterators met) |
| `defer` takes only a void call, cannot `try`, cannot transfer an owner; no error-path-only form | SPEC.md:401-402 | `docs/design/cleanup-design.md`, `feat/cleanup-s1` (not merged) | X2 (capability tokens need a close that can fail) |
| Return analysis is syntactic and conservative over loops | SPEC.md:65-66 | none needed; recorded limit | L |

### 3.6 Modules

| Gap | Today | Design | Priority |
| --- | --- | --- | --- |
| Imports are selective only, with a bundled `core.*` fallback | SPEC.md:52-53, SPEC.md:528 | `feat/collections` (docs/reference/collections.md: `base:`, `core:`, `vendor:`, qualified imports, E290-E295) | E3 |
| Named collection roots from the CLI or a config file exist | `--collection name=dir` and the `[collections]` table of `crank.toml`, found at or above the source (`crank_lang/frontend/modules.py` `CONFIG_FILE`; SPEC.md "Modules and target contract", E296; `tests/test_collection_imports.py`) | `feat/collections` (merged) | met |
| Record fields are public by default while declarations are private by default | SPEC.md:542 | **NONE**; kept as is (Q3) | R |
| No directory modules or re-exports | one file is one module (SPEC.md:528-532) | `feat/collections` (optional directory re-exports) | X3 |
| No conditional compilation by target or profile | only CLI `--profile` (crank.py:213) | **NONE** (4.7) | X5 |

### 3.7 Text

| Gap | Today | Design | Priority |
| --- | --- | --- | --- |
| No validated text type | `core.text.Text` exists (`core/text.crk`: `from_slice`, `from_bytes` validate); `bytes(s)` and `view(s)` give a read-only `[]u8` over a `str` (#130, SPEC.md:127-145) | `docs/design-stdlib` (`core.str`, D3.7); `docs/reference/text.md` | E3 (met in `core.text`) |
| Slices and errors cannot be stored in buffers | "Slices, errors, contexts ... are excluded" (SPEC.md, Ownership). A `str` is stored like a number in buffers, lists and slabs, because its bytes are static | `docs/design-stdlib`; `docs/design-handles` | E3 (met for `str`) |
| No general formatting; `print` takes one supported value | `print` unchanged. `core.format_float` prints shortest round-trip `f64` and `f32` (#121, Ryu tables in `runtime/c/c_float_ryu.h`); no format strings | `docs/design/text-format-design.md`; `feat/format-f1`, `feat/format-f2`, `feat/float-format` | E3 |
| No character or code-point type, no string escapes beyond JSON and `\xNN` | Code points are walked by a library iterator, `core.code_points.CodePoints` over a `Text` (`core/code_points.crk`, merged by #122; #126 made its step cheaper); there is still no scalar `char` type | `docs/design/text-format-design.md` should own the type | X3 (iteration met) |
| No interning | `core/text_intern.crk` merged by #116 | `docs/design-stdlib` (`core.intern`); `feat/text-intern` (merged by #116) | X3 (met) |

### 3.8 Numerics

| Gap | Today | Design | Priority |
| --- | --- | --- | --- |
| Wrapping arithmetic only for `u64` add and multiply | SPEC.md:150-152 still says so. Code on dev has more: `INT_BINARY_INTRINSICS` in `crank_lang/frontend/frontend.py` lists `int.wrapping_add/sub/mul`, `rotate_left/right`, `wrapping_shift_left`, `saturating_*`, `floor_div/rem` and `checked_*` (numeric intrinsics carried by #121 and #122 `feat/kernel-k4`); no SPEC text or `docs/design/numerics-design.md` update yet | `docs/design/numerics-design.md`; `feat/numerics-n1` | X3 (SPEC text open) |
| No saturating or overflow-reporting forms | `int.saturating_*` and `int.checked_*` are in `INT_BINARY_INTRINSICS` (`crank_lang/frontend/frontend.py`, #121/#122); not yet in SPEC.md | `docs/design/numerics-design.md` | X3 (SPEC text open) |
| No bit intrinsics (count, byte swap); rotate exists | `int.rotate_left/right` in `crank_lang/frontend/frontend.py` (#121/#122); count and byte swap not found in `crank_lang/frontend/frontend.py`; two little-endian loads (SPEC.md:153-156) | `docs/design/numerics-design.md` | X3 |
| No 128-bit integers, no SIMD; atomics exist single-threaded | `base:atomic` (`base/atomic.crk`: `Cell(T)`, `Order` with acquire, release and acq_rel needing `unsafe`, E763-E764) merged by #122; native lowers to `__atomic` builtins. 128-bit and SIMD still absent from `NUMBERS` (`crank_lang/frontend/frontend.py:248`) | `docs/design/atomics-design.md`; `feat/atomics-s1`, `feat/atomics-s2` (merged by #122); numerics for the rest | L (SIMD: Q4) |
| Float maths library (beyond IEEE operators); float formatting exists | Float printing: `core.format_float` (#121). nbody uses a `sqrt` domain check and float facts (#128: `crank_lang/ir/float_facts.py`). No wider maths library | `docs/design/numerics-design.md`, `docs/design/text-format-design.md` | X3 (formatting met) |
| Shifts are checked multiplications | SPEC.md:567-568; `int.wrapping_shift_left` exists in `crank_lang/frontend/frontend.py` | `docs/design/numerics-design.md` | L |

### 3.9 Concurrency

| Gap | Today | Design | Priority |
| --- | --- | --- | --- |
| Structured tasks, cancellation and deadlines exist; threads and executors beyond them do not | SPEC.md:1394-1475: `task_scope` (C1), cancellation tokens (C2), `task.request_cancel`, `time.Clock` with `time.cancel_after` and live deadline reads in `task.check` (#126; E309). #121 scales the inline task cutoff with batch size and takes back unstarted pool tasks. Atomics: see 3.8 | `docs/design/concurrency-design.md` (slices C0-C8); `feat/tasks-c1`, `feat/parallel-tasks`, `feat/tasks-deadline-live-2` | X4 (slices beyond C2 open) |
| Runtime is single-threaded (allocator, free list) | SPEC.md:520-523, SPEC.md:640 | `docs/concurrency-design` section 5; `docs/memory-design` | E4 |
| Arena lending to one task | lock 6 amendment not approved | `docs/concurrency-design` section 3 | E4 (owner answer) |
| Async I/O and WASI 0.3 | not designed (docs/design/design-order.md section 1) | **NONE**, deliberately after phase 4 | L |
| No concurrent append-only container (stable chunks, length published with a release store) | `core.pool` is dense with swap-remove (docs/reference/pool.md:3-5); slab growth reallocates (docs/design/handles-design.md:155) | **NONE**; with the `core:sync` slice (docs/design/atomics-design.md slice S6; docs/design/concurrency-design.md:752) | L |

### 3.10 Interop

| Gap | Today | Design | Priority |
| --- | --- | --- | --- |
| C imports take six scalar types and `[]u8` only | SPEC.md:27-30, SPEC.md:727-730 | `docs/design-interop` sections 1-4 (E213-E217) | X5 |
| Exports are scalar-only and not a WIT ABI | SPEC.md:591-594 | `docs/design-interop` section 6 | X5 |
| No WASI host beyond standard streams | `crank build --wasi` emits a WASI preview 1 command module (`_start`) whose stdout, stdin and exit status use `fd_write`, `fd_read` and `proc_exit`, on both Wasm backends (`crank_lang/backends/shared/wasi_target.py`; `tests/test_wasi.py`); `os.args` and `os.env` use `args_get`/`environ_get` (`crank_lang/backends/direct_wasm/wasi_os.py`). No `path_open` or preopens, so `core:fs` is unavailable under WASI; Direct Wasm cannot print floats with `--wasi` (E213; fix on `feat/direct-wasi-floats`); no Component Model | `docs/design/interop-design.md` (WASI 0.1 / 0.2 choice) | X5 (stdio met; files and components open) |
| `main` takes `()` or `(host: Host)` | `Host` tokens landed in #109 and #116 (SPEC.md:741-790, E141-E144); #126 puts `Host` and `stdio` in the prelude and adapts every root export that takes a `Host`, including Direct Wasm | `docs/design-stdlib` section 3; `feat/host-capabilities`, `feat/host-io` (merged by #109, #116) | X2 (met) |
| `IO` is bound from `Host`; its fields are still erased at run time | #126: `with IO = stdio(host)` is the only way to bind `IO`; the literal `IO {}` is E141 everywhere outside `core.host` (SPEC.md:780-785). `IO` is typed from the `Host` stream rights, but `read_stdin` and `write_stdout` still use the fixed host imports and no backend reads a handle (SPEC.md:778-782). SPEC.md:658 still calls `IO` an empty context | same; `docs/reference/resource-profiles.md` | X2 (typed capability met; runtime handle open) |
| No random, network or process capability; clock, arguments and environment exist | Monotonic clock: `time.monotonic(host)` and `time.Clock` (#126, SPEC.md:1450-1475; Wasm imports `env.monotonic_ns`). Arguments and environment: `os.args(host, mut alloc)` and `os.env(host, mut alloc, name)` (#134; `crank_lang/frontend/frontend.py` `os.args`, `crank_lang/backends/c/os_host.py`, WASI `args_get`/`environ_get` in `crank_lang/backends/direct_wasm/wasi_os.py`; `tests/test_os_host.py`). Files: `Host.files` (SPEC.md:669). Random, network and `Exec` absent | files, process exit: `docs/design-stdlib`. Random, network, `Exec`: **NONE** (4.5) | X5 for random (WASI worlds), L for network |

### 3.11 Tooling

| Gap | Today | Design | Priority |
| --- | --- | --- | --- |
| Formatter exists | `crank fmt FILES [--check]` rewrites files in the canonical layout (`crank_lang/tooling/source_formatter.py`; `.github/workflows/format.yml` checks the tree; `tests/test_formatter.py`) | `docs/design-tooling` section 2 (merged) | met |
| Language server exists | `crank lsp` serves LSP on stdio: diagnostics, hover, references, rename, completion, signature help, inlay hints, semantic tokens and formatting (#136; `crank_lang/tooling/lsp_server.py`, `tests/test_lsp_server.py`) | `docs/design-tooling` section 1 (merged) | met |
| No debug information | "no ... custom native debug backend" (SPEC.md:589) | `docs/design-tooling` section 4 | R |
| No documentation generator or doc comments | comments are `//` only (SPEC.md:51) | `docs/design-tooling` section 5 | R |
| No optimisation pipeline of its own | "no SSA optimization pipeline" (SPEC.md:589) | none; clang and the Direct Wasm peepholes carry it | L |
| No source-level trap location in release builds | not specified | **NONE** (4.6) | R |
| No performance hints (loop-invariant calls, arena allocation on every loop iteration, large value copies in loops) | diagnostics are E and W codes only; no lint command | **NONE**; warnings only, never a change in behaviour; would use the effects analysis and the JSON diagnostics of docs/design/tooling-design.md | L |
| No compiler-throughput gate | opt-in phase profiles (docs/guides/compiler-profile.md); the cachegrind gate covers runtime benchmarks only | **NONE**; instructions per source line for `crank check` on docs/reports/compiler-workload.md, count-gated like the benchmarks, no wall-time gate | R |

### 3.12 Testing

| Gap | Today | Design | Priority |
| --- | --- | --- | --- |
| `test "name" { }` blocks exist with `crank test --backend all` | SPEC.md:31; crank.py:203-209. #130 added test blocks to every `tests/pass` fixture and `crank` now reports `no tests: <file> declares no test blocks` instead of 0/0 (`crank.py:100-101`) | exists | not a gap |
| Test selection and expected-trap tests exist | `crank test --filter TEXT` and `test "name" traps R004 { }` on four backends (SPEC.md "Tests"; E717; `crank_lang/tooling/run_tests.py`, `tests/test_test_runner.py`) | 4.8 rules 1-2 | met |
| No per-test allocator; the only capability a test receives is `(host: Host)`. The leak check exists: a test that ends with more live allocations than it began with fails on four backends (SPEC.md "Tests") | SPEC.md "Host capability tokens" | 4.8 rule 3 | X3 |
| No fuzzing or benchmarks for user code | `tools/checks/fuzz_differential.py` fuzzes the compiler, not user programs (tools/checks/fuzz_differential.py:1-9) | **NONE** (4.8) | R |
| No coverage | none | **NONE** (4.8) | L |
| Interpreter step budget is the only runaway guard | R001 (crank_lang/interpreter/runtime.py:225); `--steps` (crank.py:207) | **NONE** (4.8: per-test budget) | X3 |

### 3.13 Build and packages

| Gap | Today | Design | Priority |
| --- | --- | --- | --- |
| No package manifest, lockfile or dependency resolution | `build` compiles one complete program (crank.py:210) | `docs/design-tooling` section 3 (E801-E805); `docs/tooling-design` is the only artefact | X6 |
| No separate compilation as a user-visible unit | whole-program typed IR (SPEC.md:557) | `docs/design-tooling`; `docs/reference/collections.md` "Module identity and cache impact" | L |
| No cross-compilation or target list | native64 and wasm32 layouts only (SPEC.md:559-562) | **NONE** (4.7) | R |
| Release flags are CLI-only | `--release`, `--target-cpu`, `--native-lto` (`crank.py:261`; `auto` picks thin LTO, #121) | `docs/tooling-design` | R |
| Compiler is Python | ROADMAP.md:68 | `docs/design-tooling` section 6 | X6 |

### 3.14 Stability

| Gap | Today | Design | Priority |
| --- | --- | --- | --- |
| No numbered release, no compatibility promise | docs/guides/versioning.md:3-8 | policy exists (docs/guides/versioning.md:12-30); mechanism **NONE** (4.9) | R |
| No deprecation mechanism in the language | W001 and the proposed W140 are ad hoc (docs/design/design-order.md section 3) | **NONE** (4.9) | R |
| Specification is a development draft that follows the implementation | SPEC.md:1-8 | **NONE** (4.9) | R |
| Diagnostic codes have a registry only on a branch | `docs/design-order` | merge it | E3 |
| Reserved-name rule is a source-compatibility restriction | E207 (SPEC.md:538-540) | recorded | not a gap |

### 3.15 Logic-flaw prevention

Motivation: NemesIIS (CVE-2026-142748) involved no memory corruption. It chained
a path-parse differential, string-built code and runtime compilation. Memory
safety does not stop that class, so these rows list what Crank would need to
make each link of such a chain a compile error or an explicit capability. State
as of `origin/dev` 26269ac, 2026-12-11.

| Gap | Today | Design | Priority |
| --- | --- | --- | --- |
| Distinct newtypes | Only the one-private-field record convention (4.4, SPEC.md:542-546); no `distinct` form | `docs/design/distinct-types-design.md` (proposal; replaces the 4.4 convention) | E3 (raised from L) |
| Enforced capability effects | `crank_lang/semantics/function_effects.py` is informational: its docstring says it certifies neither purity nor optimization safety, and `crank` only reports it | `docs/design/capability-effects-design.md` (proposal) | E3, part of phase 2 |
| `DirCap` / `openat` handles and a parsed `Path` type | No merged design; `Host.files` takes a path as `[]u8` (SPEC.md:669-671); an earlier openat sketch is on `docs/design-stdlib` (STDLIB-DESIGN.md) | `docs/design/capability-effects-design.md` (proposal) | X3, with file I/O |
| Typed interpolation builders (`SqlQuery`, `ShellCmd`, `HtmlTemplate`) | none; strings are the only builder input | **NONE**; needs distinct newtypes and traits (#85) | L |
| Scoped `unsafe(...)` | `unsafe { }` is one unconditional block (SPEC.md:1019-1021) | extends `docs/design/unsafe-model-design.md` | L |
| Uninitialised read buffers for I/O | `read_stream` and `read_file` allocate and fill (SPEC.md:661-691); no uninitialised buffer type | **NONE**; with phase 2 I/O | X2 |
| Separate `MonotonicInstant`, `WallInstant` and `Duration` | monotonic clock exists (#126): `time.Clock` and `time.now(clock)` return `i64` nanoseconds (SPEC.md:1450-1475); no distinct types | **NONE**; with newtypes | E3 |
| `core:bench` with keep/clobber | no `core.bench` module; keep and clobber appear only in docs/status/kernel-suitability.md:355 | **NONE** | L |
| Wasmtime with `--wasm-memory-guard-size=0` | `scripts/check_wasmtime.py` runs Wasmtime through its Python API with default settings; no workflow sets the flag | cheap CI addition | R |
| CBMC on `runtime/c/c_runtime.h` and `runtime/c/c_arena_runtime.h` | no CBMC anywhere in the repository | research | L |
| MSan / valgrind memcheck | only UBSan (`tools/checks/kernel_k0_checks.py ubsan`, correctness.yml); valgrind is installed for cachegrind only; MemorySanitizer is mentioned as an option in docs/design/unsafe-model-design.md:439 | **NONE** | R |
| p95 / p99 for timing rows | gates use instruction counts; no percentile columns in `tools/bench/bench_changed.py` | **NONE** | L |
| Rename `crank` / `.crk` to `crank` / `.crk` | mechanical; `docs/design/tooling-design.md` already names the command `crank` | one PR, once no other branch is in flight (after `feat/qualified-patterns`) | L |

Rejected: `__builtin_expect` cold hints on `try` failure paths. Measured in CI
on 2026-12-11: expressions +2.06%, binary-trees +1.67%, nbody +0.30%
instructions. Added in 32a14f7, removed in fee05f5 (#125). Revisit only with
wall-time evidence.

Already covered:

- `tests/reject` (418 entries by `ls tests/reject | wc -l`) serves as
  compile_fail, each with its exact code.
- `tools/checks/fuzz_differential.py` plus `.github/workflows/fuzz-nightly.yml`.
- The UBSan K0 gate (`tools/checks/kernel_k0_checks.py ubsan`, correctness.yml).
- The cachegrind gate (`benchmark-cachegrind.yml`).
- Lean scope as decided in `docs/design/lean-oracle.md` (conditional go, small scope).
- The `base`/`core`/`vendor` layout.
- No implicit numeric conversion (SPEC.md:69). Named lossy conversions are
  designed in `docs/design/numerics-design.md` C3 but not implemented.
- No runtime compilation (the ahead-of-time rule in SPEC.md, Modules and
  target contract).

## 4. Gaps no design covers: decided rules

Each subsection is a decision, not a list of options. Open points are in
section 10.

### 4.1 Patterns (E700-E704)

1. `match` gains a final wildcard arm `_ { ... }`. It is the only arm
   allowed to cover more than one variant. An exhaustive match without it
   stays exhaustive: adding a variant is still a compile error there.
2. `match` accepts integer, `bool` and `u8` byte scrutinees with literal
   arms and inclusive ranges (`48..=57`). Such a match requires `_` unless
   the arms cover the type.
3. One level of nesting: a payload binding may itself be a variant pattern
   (`Expr.Unary(Op.Neg)`). Deeper nesting is rejected (E703), because each
   level adds a tag load that should be visible.
4. No guards. An `if` inside the arm is the same code and keeps
   exhaustiveness checkable without a solver (matches SPEC.md:88-91's
   refusal of path-sensitive proofs).
5. `match` and `if` stay statements. A value is produced by assignment in
   each arm; definite-assignment already covers it.
6. Arms never call user code (lock 3: operators never call user code).
   String scrutinees are therefore rejected (E704); compare with
   `text.equal` in an `if` chain or intern first.

Zero cost when unused: a match with no new form lowers exactly as today.
Codes: E700 wildcard arm not last or duplicated; E701 literal arm type
mismatch or overlap; E702 non-exhaustive literal match without `_`;
E703 pattern nested more than one level; E704 scrutinee type not matchable.

### 4.2 Constants (E705-E709)

1. `const NAME: T = expression` at module level, private by default,
   exportable with the existing `export`.
2. The initialiser is evaluated by the compiler from literals, other
   constants, arithmetic with the checked semantics (an overflow is a
   diagnostic, E706), record and array constructors, and `comptime` integer
   forms already accepted (SPEC.md:79-81). No calls, no allocation, no
   capability: a constant can never fail at run time, so no `try` applies.
3. Constants are immutable. There are still no mutable globals
   (SPEC.md:114); backends keep relying on that.
4. A constant is usable where an integer `comptime` argument or array
   length is expected when its type is an integer.
5. General compile-time execution stays out. It is revisited only with a
   measured need from the self-hosted compiler.

Codes: E705 initialiser is not a constant expression; E706 constant
evaluation overflows or divides by zero; E707 constant cycle; E708 owning or
capability type in a constant; E709 reserved.

### 4.3 Tuples and multi-payload variants (E752-E754)

1. No anonymous tuple type. A function that returns two values returns a
   named record; naming must be clear with no hidden intent, and `.0` hides
   it.
2. Enum variants gain named-field payloads:
   `Binary { op: Op, left: Id(Expr), right: Id(Expr) }`. The layout is that
   of today's single record payload; the declaration is shorter, nothing
   else changes.
3. Destructuring is by field name in a `match` arm
   (`Expr.Binary { op, left, right }`) and in `let` for records
   (`let Point { x, y } = p`). Ownership follows the existing whole-value
   move rules field by field.

Codes: E752 unknown or missing field in a destructuring pattern; E753 field
bound twice; E754 destructuring would move out of a borrowed value.

### 4.4 Type aliases and distinct types

1. `type Name = Existing` is a transparent alias, for long generic
   applications only. It introduces no new type identity.
2. Distinct types are records with one private field (SPEC.md:542-546
   already gives controlled construction). No new mechanism; `keypolicy`
   (SPEC.md:850) stays the only nominal policy wrapper.

Uses E709 for a cyclic alias. No other code.

### 4.5 Clock, random, environment, network, process

1. Each is a host token under lock 2, descending from `Host`:
   `host.clock`, `host.random`, `host.env`, later `host.net` and
   `host.exec`. Rights only shrink; none exists in the freestanding profile.
2. Every operation is `try` at its line and takes the token as an explicit
   argument: `let now = try clock.monotonic_now(host.clock)`.
3. Module placement: `core:time`, `core:random`, `core:env`, `core:net`,
   `core:process`. Nothing in `base:` touches the host.
4. Seeded hashing (ROADMAP.md:46) takes its seed from `host.random` once,
   in `main`, and passes it to the map constructor. No hidden global seed.
5. Network is not designed here; it waits for concurrency (blocking sockets
   without tasks would be redesigned at once).

Codes come from the capability range E140-E149 (E145-E149 are free), owned
by `docs/design-stdlib`; this document takes none.

### 4.6 Traps, stack depth and diagnostics at run time (E750-E751)

1. A trap stays an abort. No unwinding, no recovery (SPEC.md:403);
   isolation is a fresh process or Wasm instance.
2. Every trap reports its code (R001-R099), and in non-release builds the
   source location. Release builds carry a location table in a section that
   is not loaded (native: a non-allocated ELF section; Wasm: a custom
   section), so the cost is file size only.
3. Stack overflow is a defined trap, R011, on every backend: native uses a
   guard page and the stack protector that already stays on
   (ROADMAP.md:33); Wasm engines trap on exhaustion already and the host
   maps it to R011; the interpreter counts frames.
4. `--stack-limit <bytes with units>` sits beside `--memory-limit` and
   uses the same unit parser.
5. A freestanding build may name one `trap_handler` function in the entry
   module, `fn(code: u32) -> void`, called before the abort. It may not
   allocate or use a capability (E750) and there is at most one (E751).

R011 extends the trap range in use (R001-R006, R010, R099); it is not in a
free E range and needs a registry line.

### 4.7 Targets and conditional compilation (E715-E716)

1. Targets are named triples of (architecture, operating system, profile).
   Supported in tier 1: `x86_64-linux`, `aarch64-linux`, `wasm32` with
   profiles hosted and freestanding. A target is tier 1 only if CI runs the
   differential suite on it.
2. `usize` stays 64 bits on all tier 1 targets (SPEC.md:599). A 32-bit
   native target is out of scope until an owner decision (Q5).
3. Conditional compilation is by **file**, not by expression: a module may
   have variants `name.linux.crk`, `name.wasm32.crk`; the resolver picks one
   and all variants must export the same signatures (E715). No `#if`, no
   `when` block: code that is not compiled is not checked, and unchecked
   code breaks the rule that unused definitions are still checked
   (SPEC.md:71-72).
4. A variant with no file for the selected target is E716.

### 4.8 Testing (E717-E718)

1. `crank test FILE --filter TEXT` selects tests by substring of the name.
2. `test "name" traps R004 { ... }` passes only if the body traps with that
   code. Each such test runs in its own process or instance, because a trap
   aborts (4.6).
3. A test is a function with an explicit parameter list for what it needs:
   `test "reads" (alloc: mut Allocator, dir: Dir) { ... }`. The runner
   supplies a bounded test allocator and a temporary directory token. No
   implicit context.
4. A test that ends with live allocations from the test allocator fails.
   This is the leak check, and it is free because the allocator counts.
5. `crank test --backend all` stays the default in CI: a test passes only
   if all four backends agree.
6. Fuzz and benchmark entry points are ordinary exported functions with a
   fixed signature (`fn fuzz_NAME(input: []u8) -> !void`), driven by
   tooling. No new syntax.
7. Coverage is derived from the existing instruction profiles
   (`tools/profiling/wasm_instruction_profile.py`, `crank_lang/tooling/native_instruction_profile.py`); no
   instrumentation mode is added.

Codes: E717 malformed test declaration or unknown trap code; E718 test
parameter type the runner cannot supply.

### 4.9 Stability mechanism (E719, W700)

1. The registry in docs/design/design-order.md becomes `docs/DIAGNOSTICS.md` on `dev`,
   and a unit test fails if a code in the tree is missing from it.
2. `deprecated("use core:fs.read_file") export fn ...` is the one
   deprecation form. A use is warning W700; it never changes behaviour.
3. SPEC.md gains a conformance index: each normative paragraph names the
   test files that pin it. A paragraph without a test is marked
   "unpinned"; the 1.0 gate is zero unpinned paragraphs.
4. Source files carry no edition marker before 1.0. At 1.0 the manifest
   (packages design) names the language version; the compiler accepts
   exactly the versions it lists.
5. The C ABI, module artifacts and layouts stay explicitly unstable
   (docs/guides/versioning.md:27-30, SPEC.md:563-564) until stated otherwise.

Code: E719 malformed `deprecated` attribute.

## 5. Comparison

The URLs below were fetched for existence only (HTTP 200 on 2026-12-10,
`curl -sL -o /dev/null -w '%{http_code}'`). **Every statement about another
language in this table is from memory and unverified against the linked
page.**

| Topic | C | Rust | Go | Zig | Odin | Crank decision |
| --- | --- | --- | --- | --- | --- | --- |
| Patterns | `switch` on integers, fallthrough | exhaustive `match` with guards, nesting, bindings | `switch`, type switch; not exhaustive | exhaustive `switch` with ranges, `else` | `switch` with ranges, `#partial` | exhaustive, wildcard, ranges, one nesting level, no guards (4.1) |
| Constants | macros, `constexpr` in C23 | `const`, `const fn` | untyped constants | `comptime` evaluation of ordinary code | constants, `when` | typed `const`, no calls (4.2) |
| Tuples | none | tuples, tuple structs | multiple returns | anonymous struct tuples | multiple returns | named records only (4.3) |
| Conditional compilation | preprocessor | `cfg` attributes | build constraints and file suffixes | `comptime` branches on `builtin` | `when`, file suffixes | file variants only (4.7) |
| Tests | none in language | `#[test]`, `should_panic`, `cargo test` filter | `testing` package, native fuzzing | `test` blocks, testing allocator with leak detection | `core:testing` | `test` with explicit parameters and counted allocator (4.8) |
| Abort and recovery | `abort`, signals | panic with unwind or abort, hook | `panic`/`recover` | panic handler, safety-checked traps | panics, assertion handler in context | abort only, one optional handler (4.6) |
| Stability | ISO revisions | editions, stability attributes | Go 1 compatibility promise | pre-1.0, breaking | dated releases | pinned spec paragraphs, `deprecated`, version in manifest (4.9) |

Sources: C23 working draft N3220
<https://www.open-std.org/jtc1/sc22/wg14/www/docs/n3220.pdf>; Rust
Reference, patterns <https://doc.rust-lang.org/reference/patterns.html>,
constant evaluation <https://doc.rust-lang.org/reference/const_eval.html>,
constant items <https://doc.rust-lang.org/reference/items/constant-items.html>,
tuples <https://doc.rust-lang.org/reference/types/tuple.html>, attributes
<https://doc.rust-lang.org/reference/attributes.html>, panic hook
<https://doc.rust-lang.org/std/panic/fn.set_hook.html>, editions
<https://doc.rust-lang.org/edition-guide/>, `cargo test`
<https://doc.rust-lang.org/cargo/commands/cargo-test.html>, platform tiers
<https://doc.rust-lang.org/rustc/platform-support.html>; Go specification
<https://go.dev/ref/spec>, compatibility <https://go.dev/doc/go1compat>,
testing <https://pkg.go.dev/testing>, fuzzing
<https://go.dev/doc/security/fuzz/>, time <https://pkg.go.dev/time>; Zig
language reference <https://ziglang.org/documentation/master/>; Odin
overview <https://odin-lang.org/docs/overview/>.

What Crank takes: Zig's and Rust's exhaustive matching; Go's and Odin's
file-suffix target selection (without Odin's `when`); Zig's leak-detecting
test allocator, made an explicit parameter instead of a global; Rust's
target tiers defined by CI. What it refuses: Go's `recover`, Rust's guards
and unwinding, Zig's general `comptime`, Odin's implicit `context` (owner
decision), the C preprocessor; linear must-consume arenas, since owners
are already destroyed at their last use and `MustConsume` is kept for
cleanup that can fail (docs/design/cleanup-design.md:20-25); a direct
machine-code backend without per-module objects, since clang carries
optimisation (SPEC.md:936, section 3.11) and native reuse is keyed on
per-module objects (docs/internals/native-incremental.md:21-25).

## 6. Interaction with the other designs

| Design | Interaction |
| --- | --- |
| docs/design/memory-design.md (`docs/memory-design`) | 4.6's `--stack-limit` reuses the `--memory-limit` unit parser and profile table (D4-D5). 4.8's test allocator is an ordinary bounded allocator from D3; the leak check needs its live-allocation count. 4.2 constants never allocate, so they add no failure site under the one failure rule (D6-D7). |
| docs/design/concurrency-design.md (`docs/concurrency-design`) | 4.6: a trap in any task aborts the process, as that design's cancellation section assumes no trap recovery. 4.2 constants are immutable and need no row in its type table. 4.8: each test runs on one task; a test that needs `task_scope` takes `host.threads` as a parameter. 4.5 network waits for it. |
| docs/reference/collections.md (`feat/collections`) | New modules land as `core:time`, `core:random`, `core:env`, `core:testing`; nothing new in `base:` except the trap-handler hook. 4.7 file variants extend its resolution order by one step (variant before plain file) and must enter its module identity hash. Calls stay qualified. |
| Traits (`feat/traits-2`, `docs/design-traits`) | 4.1 arms never call `Eq` or `Ord` implementations (lock 3). 4.3 destructuring applies to trait-bounded `T` only as a whole-value move. Function values (in flight) decide whether 4.8's fuzz entry points can be passed rather than named. |
| Typed errors (`docs/typed-errors-design`) | 4.1 and 4.3 are what make typed error enums pleasant to handle: wildcard arm for "any other error", named-field payloads for error detail. Typed errors should not ship before 4.1 rule 1. |
| Handles (`docs/design-handles`) | 4.3 named-field variants are the natural AST node shape with `Id(T)` fields; H5 storage rules apply to each field. |
| Interop (`docs/design-interop`) | 4.7 file variants are how a `vendor:` wrapper differs per target; E212 (C layer is native only) stays. Narrow integers (numerics) are an entry need for `extern "C" type`. |
| Tooling (`docs/design-tooling`) | 4.9 rule 4 needs the manifest; 4.6 rule 2 is its debug-information section's line table; 4.8 rule 1 and 6 are driver work in D6. |

## 7. Lowering notes per backend

| Feature | Interpreter | Native C | Clang Wasm | Direct Wasm |
| --- | --- | --- | --- | --- |
| Patterns (4.1) | lowered before execution to scoped bindings and branches, as matches are today (SPEC.md:557) | same IR; dense literal arms become a C `switch` | same C | `br_table` for dense arms, compare chain otherwise |
| Constants (4.2) | folded in typed IR; aggregates become immutable values | scalars inline; aggregates `static const` | same C, data segment | scalars as `i32.const`/`i64.const`; aggregates in a passive-free data segment, read-only by construction |
| Named-field variants, destructuring (4.3) | desugared to the existing single-record payload | unchanged layouts (SPEC.md:559) | unchanged | unchanged |
| Trap location and R011 (4.6) | frame counter raises R011; location already known (crank_lang/interpreter/runtime.py:225) | guard page plus `SIGSEGV` on an alternate stack mapped to R011; location table in a non-allocated section | debug builds met: the `trap_report` export and the host's R011 mapping (HOST-ABI.md "Trap reports"); release location table open | same; texts in a passive data segment |
| File variants (4.7) | resolver only; interpreter takes the host target or `--target` | resolver only | resolver only | resolver only |
| Tests with parameters (4.8) | runner constructs tokens | generated `main` per test binary; trap tests in a child process | one instance per trap test | same |
| `deprecated` (4.9) | checker only | none | none | none |

None of these adds an instruction to a program that does not use the
feature; each slice proves it with
`python3 tools/bench/bench_changed.py --base origin/dev --candidate HEAD --samples 1 --max-count-increase 1`.

## 8. Recommended order

Across all designs, by what unblocks the next ROADMAP phase. Items on one
line can run in parallel worktrees; each touches `crank_lang/frontend/frontend.py`, so they are
released to review one at a time (docs/design/design-order.md section 1).

| Step | Work | Unblocks |
| --- | --- | --- |
| 0 | Merge `docs/design-order`; move the registry to `dev` (4.9 rule 1) | every later code allocation |
| 1 | Memory: `--memory-limit`, explicit allocator arguments (`docs/memory-design`) | phase 2 exit |
| 2 | `Host` tokens and real `IO` (`docs/design-stdlib` D3.1); cleanup / defer design | phase 2 exit |
| 3 | Collections (`feat/collections`), then typed errors, then `Option(T)` | phase 3 entry; fixes the error table before any `core:fs` signature |
| 4 | Patterns 4.1, named-field variants 4.3, constants 4.2 | typed errors become usable; self-hosted parser shape |
| 5 | Traits (`feat/traits-2`), numerics (narrow integers, wrapping forms, bit intrinsics), iteration | generic sort, hashing, user collections |
| 6 | Handles (`Slab`/`Id`, `Pool`, `Box`), text and formatting, interning | phase 3 exit; binary-trees gap |
| 7 | Testing 4.8, formatter, trap locations 4.6 | library quality before it grows |
| 8 | Unsafe / memory model, then the C layer (`docs/design-interop` 1-4), file variants 4.7 | phase 5 entry |
| 9 | Concurrency C0-C8; clock and random tokens 4.5 | phase 4 exit |
| 10 | WASI 0.2 and components; function values and closures | phase 5 exit |
| 11 | Packages and lockfile, language server, debug information, documentation | phase 6 entry |
| 12 | Self-hosted compiler; then stability mechanism 4.9 rules 2-4 and the first numbered release | phase 6 exit; release |

Phase gates this inventory adds to ROADMAP.md (proposed, not applied):

| Phase | Add to entry | Add to exit |
| --- | --- | --- |
| 2 | registry on `dev` | `defer` can close a token whose close can fail |
| 3 | typed errors, collections, `Option(T)` | patterns 4.1, constants 4.2, named-field variants 4.3, test parameters 4.8 |
| 4 | thread-safe allocator variant | trap in a task aborts with R-code and location |
| 5 | unsafe / memory model, narrow integers | file variants 4.7; clock and random tokens |
| 6 | formatter, packages | specialization limit measured on the compiler itself |
| release | | zero unpinned SPEC paragraphs; tier 1 targets in CI; R011 |

## 9. Slice plan for the uncovered gaps

Each slice lands on all four backends with differential tests and a count
gate run; "no count change" means
`tools/bench/bench_changed.py --samples 1 --max-count-increase 1` passes on the
existing benchmark set.

| Slice | Content | Measurable exit |
| --- | --- | --- |
| G0 | Registry to `docs/DIAGNOSTICS.md` plus the test in 4.9 rule 1 | test fails when a code is removed from the registry; no count change |
| G1 | Wildcard arm (4.1 rule 1) | `selfhost/parser.crk` compiles with at least one exhaustive match rewritten to `_` and identical output on four backends; E700 reject tests; no count change |
| G2 | Literal and range arms (4.1 rule 2) | `selfhost/lexer.crk` character classification rewritten as one `match`; Direct Wasm instruction count for the lexer benchmark not above the `if` chain it replaces |
| G3 | Named-field variants and destructuring (4.3) | layouts JSON for a converted enum byte-identical to the single-record form; E752-E754 reject tests |
| G4 | `const` (4.2) | constants usable as array lengths; emitted C and Wasm contain no initialiser code (zero instructions executed before `main`); E705-E708 reject tests |
| G5 | Trap locations and R011 (4.6 rules 2-4) | every trap test under `tests/trap` reports the same code and line on four backends; a recursion test traps R011 on all four; release binary's loaded segments unchanged in size |
| G6 | Test filter, trap tests, test parameters, leak check (4.8 rules 1-5) | a deliberately leaking test fails on four backends; a `traps R004` test passes on four; `crank test` wall time on the existing corpus within 5% (estimate target, to be measured in the slice) |
| G7 | File variants (4.7) | one `core` module with `.wasm32` and native variants; E715 and E716 reject tests; module identity hash changes when the variant changes |
| G8 | `deprecated` and W700; SPEC conformance index (4.9 rules 2-3) | index generated by a script; count of unpinned paragraphs recorded as the baseline |
| G9 | Clock, random and environment tokens (4.5), after D3.1 | seeded map takes its seed from `host.random`; word-count count gate unchanged against the fixed-seed build |

## 10. Diagnostic codes

docs/design/design-order.md section 3 (branch `docs/design-order`) assigns E140-E149,
E210-E309, E800-E819 and E900-E909. On 2026-12-10 the coordinator assigned
the blocks for the designs in flight centrally:

| Block | Design |
| --- | --- |
| E290-E299 | collections (`feat/collections`) |
| E300-E309 | concurrency (`docs/concurrency-design`) |
| E310-E319 | typed errors (`docs/typed-errors-design`) |
| E320-E329 | interop |
| E330-E339 | cleanup / defer |
| E340-E349 | text formatting |
| E350-E359 | free |
| E360-E369 | generics and function values |
| E370-E379 | unsafe / memory model |
| E380-E389 | numerics |
| E390-E399 | iteration |

Each block is read as ten codes from its stated start. The registry on
`docs/design-order` also gives interop E213-E219 and tooling E800-E819;
E350-E359 is free.

A gap in section 3 that an in-flight design covers takes its codes from
that design's block above, not from this document. For the gaps no design
covers (section 4) this document takes **E700-E719 and W700**, except
E710 and E711, which function values use, E712, unconditional self and mutual recursion
(SPEC.md, Call depth), and E713 and E714, which stored
views use (`feat/stored-views`). The trap handler takes E750-E751 and
destructuring E752-E754 instead, outside every assigned block:


| Code | Rule |
| --- | --- |
| E700-E704 | patterns (4.1) |
| E705-E709 | constants and aliases (4.2, 4.4) |
| E750-E751 | trap handler (4.6) |
| E752-E754 | destructuring (4.3) |
| E715-E716 | target file variants (4.7) |
| E717-E718 | tests (4.8) |
| E719, W700 | deprecation (4.9) |
| R011 | stack overflow trap (4.6); extends the trap list, not an E range |

The registry on `docs/design-order` lists these rows.

## 11. Open questions for the owner

Each has a recommendation; the document above assumes it.

| # | Question | Recommendation |
| --- | --- | --- |
| Q1 | X1 (several contexts per function, E270-E279) has no design. Is it still wanted now that allocators and capabilities are explicit arguments? | Withdraw X1 and keep `using` at one context. Mark E270-E279 withdrawn. Explicit arguments already cover every use the designs name. |
| Q2 | Who owns labelled `break`/`continue` and the character type: this inventory or the iteration and text designs? | Iteration owns labels; text formatting owns the character type. If either design omits it, take it as a G-slice here. |
| Q3 | Record fields are public by default while declarations are private by default (SPEC.md:542). Flip to private fields? | Keep. Flipping touches every record in six queued branches; revisit once, at the first numbered release, with a count of `private` uses. |
| Q4 | SIMD: language vectors or rely on clang auto-vectorisation? | Rely on auto-vectorisation until a benchmark under the count gate loses to C because of it; Direct Wasm has no vectoriser, so adding vectors there is a backend project, not a language one. |
| Q5 | A 32-bit native target (embedded) changes `usize` and every layout assertion. In scope before 1.0? | No. State it in docs/guides/versioning.md as out of the 1.0 scope; wasm32 with 64-bit `usize` stays the only 32-bit address space. |
| Q6 | 4.1 rule 4 refuses guards and rule 5 keeps `match` a statement. Both differ from Rust and Zig. | Accept for now; reopen only if G1-G2 show the self-hosted parser growing by more than 10% in lines against a guard-based rewrite (estimate threshold). |
| Q7 | 4.6 rule 5: a trap handler in freestanding builds is the one place user code runs after a trap. | Accept with E750's restrictions; without it an embedded host cannot log the trap code. |
| Q8 | The sibling designs listed as in flight (iteration, cleanup / defer, text formatting, generics + function values, unsafe / memory model, numerics, packages / tooling) had no branch on `origin` at 19:53 CET. | Refreshed 2026-12-11: generics + function values (#121) and unsafe / memory model (#122) are merged; iteration partly (#122); numerics and text formatting partly (#121, #122); cleanup / defer and packages / tooling are not merged. Sections 3.2, 3.5, 3.7, 3.8 were re-checked; their remaining rows say what is left. |

## 12. Evidence

No measurement was made for this document; it changes no code. Line
references were produced with `grep -n` in the worktree at 3db5a65 and
`git show origin/<branch>:<file>` for branch documents. The two numeric
thresholds in sections 9 and 11 are labelled estimates.
