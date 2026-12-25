# Review of three idea texts (December 2026)

Status: partly built.

- Built: the next steps 1 and 3 to 5 of section 1: equal binaries from any folder with `build.json`
  and `--reproduce-check`, `--explain-checks`, `crank bindgen` (SPEC.md "Declarations from a C header"), and `crank.lock` with `crank sbom`.
- Not built: the ideas marked "add later", and those that section 10 decided against. Clang Wasm
  keeps scalar code by default (step 2).

Review and proposal, 2026-12-14, base c2b6b394. "Have" and "not built" in the tables describe that
commit.

The owner pasted three texts of ideas, probably written by a tool that did not read this repository. This page
checks every idea against the code and gives a verdict.

How to read it:

- **Verdict**: *have*, *finish* (a part is missing), *add now*, *add later* (after what), *reject*.
- **Size**: S is one pull request, M two to four, L five or more. Sizes are **estimates**.
- **E1** to **E10** are the experiments at the end. A number without one is an estimate and says so.
- "(general knowledge)" was not checked against a source.

## 1. Short answer

1. The biggest speed claim in the texts is out of date. Clang already vectorises eight of eight simple slice loops
   that Crank emits for native code (E1), and bounds checks are already hoisted or proved away there.
2. Splitting slices into two parameters and adding `restrict` is *correct* for safe code, as far as 18 small
   programs could show (E2), but it gains **nothing** on the eight benchmark programs (E3). Inlining already did the work.
3. Real gaps the texts point at: native and Clang Wasm binaries are not reproducible across directories (E7), there
   is no list of the checks that stay in a program, no C header import, no lock file, and no column container.
4. The texts assume things that are not true here; see section 2.

**Next five, in order**

| # | Work | Why now | Size |
| --- | --- | --- | --- |
| 1 | Same binary from any directory: pass `-ffile-prefix-map`, add a test that builds twice | proved broken, and fixed by one flag in a one-unit test (E7); lock file, cache sharing and SBOM all need it | S |
| 2 | Measure `-msimd128` for Clang Wasm in CI, then decide the default | one flag; 1.9x to 6.9x faster on four of five loops, slower on the fifth, no clear change on whole programs on a busy laptop (E6) | S |
| 3 | A report of the checks that stay: line, kind, and the fact that is missing | 111 checked index sites in `log_summary`, 93 in `config_check` (E4), and nobody can see them without reading C | S-M |
| 4 | `crank bindgen` for C headers, as designed | item 10 of the [direction plan](language-direction.md) and part of F15; the one large missing half of C interop | M |
| 5 | `crank.lock` and `build.json`, then `crank sbom` as a thin writer on top | the design exists (T4, T-8 in [tooling-design](tooling-design.md)); an SBOM without a lock has nothing to list | M, then S |

These are small or already planned. They do not move in front of the open rows of
[completeness](../status/completeness.md).

## 2. Wrong assumptions in the texts

| The text says | What is true |
| --- | --- |
| `@align`, `@packed`, `@must_use`, `@kernel`, `SoA[T]` | No attribute syntax and no square brackets for types: `@` is E001, `Buffer[i32]` is E002 (probe). Crank writes `Buffer(i32)`, `extern "C" type`, `impl cleanup.MustConsume for T {}` |
| Crank has no destructors, only arenas and `defer` | Crank has `Cleanup`, one fixed destruction order and automatic release (SPEC.md "Destruction order"). An arena is destroyed on every exit (E9) |
| A self-hosted "Stage-1" single-process compiler | The compiler is Python and calls Clang. Self-hosting waits for the completeness list |
| A `crank.lock` with hashes exists | Designed only. A `crank.toml` table other than `[collections]` and `[permissions]` is E414 |
| `NetCap` and `ProcessCap` exist | `process`, `network` and `random` are unknown permissions (SPEC.md "Permissions per library") |
| Windows x64 calling rules matter | No Windows target; the emitted C does not support MSVC (docs/guides/calling-crank.md) |
| `mut` slices alone stop the vectoriser | Clang adds a run-time overlap test and vectorises anyway (E1) |
| Builds are deterministic to the byte | Emitted C is. Native and Clang Wasm files are not across directories (E7) |
| The tooling and self-hosting plan, "D1-D6" as open plans | Old names; see [design-order](design-order.md) |

## 3. Data layout and memory

| Idea | There today? | Is the claim true here? | Verdict, gain, size |
| --- | --- | --- | --- |
| Column container `SoA(T)`, with `push`, `swap_remove`, column slices | No. By hand it works: a record of `Buffer` fields, and that loop is vectorised (E5) | **Yes.** Two of eight `f64` fields read: 3.33 against 6.03 instructions per element; 0.50 against 1.52 ns on 1,000 rows, 0.63 against 11.5 ns on 100,000 (E5). But no benchmark or showcase has this shape | **Add later**, as item 12 of the direction plan (`Columns(T)`), when a showcase needs it. Field reflection does not exist (`comptime` covers types and integers), so it must be a compiler-known type. M-L |
| "Reflection" to build it in the library | No field access at compile time in SPEC.md | It would be a second, larger feature, and the direction plan refuses types computed by running code | **Reject** |
| `align(64)` for hot atomics | No (language-gaps 3.1, "No alignment control") | True in general, but parallel tasks run only with `--threads`, and the heap is plain `malloc` (runtime/c/c_runtime.h:425), which promises 16 bytes on x86-64 (general knowledge), so the allocators must change too | **Add later**, with C4 of [concurrency-design](concurrency-design.md). Prefer one library type, for example `atomic.Isolated(T)`, over a general attribute. M |
| `packed` records | No, by decision ([small-integers-design](small-integers-design.md), S9: `load_little_endian`, `store_little_endian`) | A packed field is a misaligned address: a hazard for references and atomics | **Reject** until a C header needs one |
| `crank inspect layout TYPE` | Half: `module.layouts.json` has size, offset and alignment of each type, native and wasm32 (E8) | True and cheap: it only prints that file | **Finish**, together with the checks report. Low value alone. S |
| Must-consume values | **Yes.** `MustConsume` gives E331 on every exit, the error path included for host tokens; an unclosed `File` is E331 (E9) | Arena and pool do not need it: they release themselves. Demanding `free` would add noise and remove nothing | **Have**; reject it for arenas |
| Must-use results | Yes: an ignored `E!T` is E151 (examples/invalid/unhandled-error.crk) | | **Have** |
| Checked relative offsets, `Offset(T, u32)` | In effect: `Slab(T)` with `Id(T)`, a 4-byte index that the checker proves, with no check at run time (SPEC.md "Slabs and ids"). Not storable to a file | "50% to 75% less memory" is the usual 8-byte against 4-byte case, not measured. Raw offsets into an arena would be addresses by another name and break lock 1 of design-order | **Reject** as offsets. **Add later**: write and read a whole slab, with one check of all ids on reading, when the key-value showcase needs it. M |
| 32-bit handles with generation | Half: `Id` is 4 bytes. `core:pool` `Handle` is three 64-bit fields, 24 bytes (core/pool.crk:18-20) | True for `Pool`: the handle is larger than the pointer it replaces | **Finish**: 32-bit slot and 32-bit generation beside the pool id gives 16 bytes; a slot is retired at its last generation, as today. Decide the pool id separately: without it a handle of another pool is not caught. S-M |
| Inline, contiguous storage, no boxes | **Yes.** `Buffer(T)` is `data, len, capacity`; lists, maps and pools store values in buffers (core/pool.crk, core/map.crk). Records nest by value | "L1 and L2 stay full" is not a fact, only a good default | **Have**. `Box` (B5) stays planned |
| Small inline storage (first N items in the record) | No; `[N]T` exists | Not asked for by a benchmark | **Add later**, after B3 and B5. M |
| Sort record fields by size | No: declaration order (E8) | Works: 32 becomes 16 bytes in a bad example. In practice **1 of 198** layouts in the two showcases would shrink, 104 to 96 bytes (E4) | **Reject** for now. Small gain, and the layout would stop matching the source. A lint in the layout command gives the same gain by hand. S |

## 4. Optimizer facts and calls

| Idea | There today? | Is the claim true here? | Verdict, gain, size |
| --- | --- | --- | --- |
| `restrict` on `mut []T` | No. Scalars have it (crank_lang/backends/c/backend.py:416); slices do not, as a slice is a struct and C's `restrict` inside a struct has no effect in Clang | **Correct** in safe code: every overlap attack is refused, also after `a = b` between two `mut` slices (E2). **No gain** on programs: within 0.03% either way (E3). On short calls 4 elements cost 16.25 instead of 19.25 instructions each, 16 elements 6.50 instead of 7.13; from 1,024 elements nothing (E3) | **Later**, when a benchmark loses to C because Clang cannot rule out overlap (decided, Q2). Never on parameters that C supplies: there C only promises (SPEC.md "C exports"). M |
| `restrict` on every pointer, read-only ones too | No | word-count -0.88%, group-by -0.41%, the rest within 0.11% (E3). An earlier attempt on `mut` records cost binary-trees 1.8% (backend.py:414). Atomic cells behind `ref` change during the call, so there it would be **wrong** | **Reject** as a default; a trial for map lookups may stay on the D1 list |
| Split slices into two scalar parameters | No: `uni_type_N`, 16 bytes | Already in two registers on x86-64 Linux; no change in any program (E3). Windows does not exist here. The `-O0` claim was not measured | **Reject** alone; it is only the way to get `restrict` |
| Records over 16 bytes by `const T * restrict` | Half: `ref T` is `const T *`, by value is a C copy (E8) | Inlining removes most of it: 0 or 1 such parameter in each of the eight benchmarks, 12 of 420 in `log_summary`, 21 of 335 in `config_check` (E4). Cost not measured | **Reject** as hidden lowering; `ref` says it in the source. Re-open if a profile shows a copy |
| Build the value in its final place | Direct Wasm fuses `try push` (docs/internals/direct-try-push.md); C leaves it to Clang | The emitted C has two copies of a 40-byte record; Clang removes them when it inlines (E8 reads the C only) | **Finish** only on evidence from a profile. Aliasing needs care: `push(mut xs, f(xs))`. M |
| Hoist bounds checks out of loops | **Yes.** `for i in 0..xs.len` has no check on `xs`; length asserts remove the others (SPEC.md "Proven check elision") | Even without asserts, Clang takes the shortest length first and vectorises the safe part (`triad_unasserted`, E1) | **Have** |
| `for i in 0..min(a.len, b.len)` | Not proven, since there is no `min` | True: the form is common | **Finish** together with `int.min`. S |
| List of the checks that stay (`--bce-lines`) | No | Useful: see E4. It must report *emitted* checks; Clang removes more | **Add now**: `crank build --checks-report`, JSON and text, with the missing fact. Put one form in `tests` to hold hot loops. S-M |
| `@checkfree` as an error | Half: `--no-trap` refuses every possible trap, for a whole build (E720) | "No check" does not guarantee vector code: a sum of floats stays scalar under exact rules (numerics-design, B6) | **Add later**, as a test on the report, not as syntax |
| Vectorised plain loops | **Yes, native**: eight of eight. [language-direction](language-direction.md) section 2 has the older numbers beside these. **No on Wasm**: Clang Wasm is built without vectors, Direct Wasm has none | E1, E6 | **Have** native; **add now** the Wasm measurement |
| Portable vectors, `VecN(T)` | Designed in full: `simd.Vector(T, N)`, [numerics-design](numerics-design.md) section 7 | `Vec8(f32)` lowers to two halves on baseline x86. Direct Wasm needs new opcodes and must give the same bits | **Add later**, originally after a benchmark loses because of it (language-gaps Q4). Scheduling decision revised 2026-12-18: explicit SIMD is phase A2 before dedicated optimization (see [roadmap](../../ROADMAP.md#phases-ahead)). L |
| Strided views, `MdView(T)` | No | Only serves NPU and TPU packages that do not exist. A stride also stops the simple bounds proof | **Reject**; a record of slice, width and stride is enough in a library |
| `select(cond, a, b)`, `clamp`, `min`, `max` | No `int.min` or `int.max` in SPEC.md; `float.min` and `float.max` are designed only | The speed claim is **false** here: a plain `if` gives `cmov` already (E10). A `select` function also evaluates both sides | **Add now** `int.min`, `int.max`, `int.clamp` and the designed float forms, for clarity. **Reject** `select`. S |
| Bulk operations | **Yes, mostly**: `read_all`, `buffer.append`, `buffer.reserve`, byte copy and search, `views.chunks`, `swap_remove`. No virtual iterators exist; `for` is static | True | **Have**. `from_sorted` for maps: later, on need |
| Shared untyped core for containers | No: growth is emitted per type (backend.py `grow_buffer`), by rule G5.1 of [generics-design](generics-design.md) | The problem is small: with inlining off, repeated names take at most 3,177 of 27,951 code bytes (11%) in `log_summary` and 870 of 24,745 (4%) in `config_check` (E4). Both programs are about 32 KB of text | **Reject** now; measure again with F20 on a compiler-sized program. Type erasure also hides the element size from Clang |

## 5. Concurrency and GPU

| Idea | There today? | Is the claim true here? | Verdict, size |
| --- | --- | --- | --- |
| No `+` or `=` on atomics | **Yes**: the value is private, E764 | | **Have** |
| Refuse sizes that are not lock-free | By type: only `bool` and integers up to 64 bits. The compile-time test E766 is designed, not built | No supported target needs it (x86-64, arm64, wasm32) | **Finish** with a new target. S |
| Explicit load and store orders | **Yes**: `atomic.MemoryOrder`; a wrong direction is E763, and weaker orders need `unsafe` (base/atomic.crk:7) | Separate names such as `load_acquire` add nothing | **Have** |
| `@kernel` to WGSL and SPIR-V in "1,500 lines" | No | Breaks three rules. WGSL has no 64-bit integers or floats (general knowledge), so `usize`, `i64` and `f64` fail; a GPU has no trap, so overflow and bounds checks have no meaning; float results may differ, so backends cannot agree. The size is not credible: it is a fifth backend plus a host API | **Reject** before 1.0. A package can call WebGPU through C with a hand-written shader |

## 6. Interop and tools

| Idea | There today? | Is the claim true here? | Verdict, size |
| --- | --- | --- | --- |
| C header to Crank | No code; designed ([interop-design](interop-design.md) C6, E324) | "Safe wrappers" cannot be generated: a header does not say who owns a pointer or how long it is. Only declarations are safe to generate; people write the wrapper | **Add now** as designed (number 4 above). M |
| Crank to C | **Yes**: `module.h`, error enums, C types, `--emit c`, static library | | **Have** |
| Crank to Rust, Go, Python, TypeScript | Tested recipes for Rust, Zig, Go and Python (docs/guides/calling-crank.md); written by hand | Each generator is a product to maintain. Owned handles do not cross yet, so `Cleanup` guards have nothing to guard | **Add later**: Python file first (direction item 11), after owned handles (item 9). S-M each |
| Skills file for agents | No `AGENTS.md` or skill in the repository | Useful: models do not know Crank and guess Rust, as the texts show. It must be tested or it goes stale | **Add now, small**: one page of short programs that `crank test` runs. S |
| `--perf-hints`: allocation or constant work in loops | No. `crank profile --alloc` counts by site | Clang moves constant work out of loops itself. "Allocation in a loop" is often right | **Add later**: start from the checks report, then one allocation hint with measured false alarms. M |
| libtcc for fast runs | No | **Wrong place.** Clang takes 1.8 of 7.7 s for a debug build of `log_summary`; the Python compiler takes most of the rest (E4). The emitted C uses `__int128`, overflow builtins and `__atomic` builtins, which tcc does not fully have (general knowledge, tcc was not tried). It would be a fifth code path to keep equal. `crank run` already interprets | **Reject**. Compiled interfaces (direction item 8) attack the larger part |
| Playground without a server | Half: `crank playground` serves a local page that runs Wasm | Needs the compiler in Wasm, so it needs self-hosting or a Python runtime in the page | **Add later**, after self-hosting. M |

## 7. SBOM

| Part | There today? | Is the claim true here? | Verdict, size |
| --- | --- | --- | --- |
| Exact list of sources | Half: `module.d` names every `.crk` file read, `core:` included. Hashes only for C inputs | True that the compiler knows it | **Finish** in `build.json` |
| Lock file | Designed (T4), not built | The texts treat it as existing | **Add now**, number 5. M |
| `crank sbom`, CycloneDX or SPDX | No | Easy after `build.json`; before it, it would list one project and nothing else. "No other tool can" is false: Rust and Go have such tools (general knowledge) | **Add later**, after the lock. One format, CycloneDX. S |
| C library name, version, licence | Objects and archives are hashed (native_build.py:463-485). `--link-library` records a name only | Licence and version must be written by a person in `vendor.toml` | **Add later**, with vendor packages (V1) |
| Permissions for each library | **Yes, the facts**: E410 enforces them and `crank fix permissions` computes them | The strong part of this idea. "Proves" is too much: with `extern` or `unsafe` in a list nothing is promised (SPEC.md) | **Finish**: write them into `build.json`. S |
| Linked or only for tests | Half: only functions reached from a root are built (G5.6) | Possible by module. C inputs stay "linked", reached or not | **Add later**, with `crank sbom`. S |
| Compiler, flags, target | Planned for `build.json` (T-8) | | **Finish**, number 5 |
| Reproducible link | **No** across directories (E7) | The texts build on it | **Add now**, number 1. S |
| Embed in the binary, with zstd, and `inspect sbom` | No | A file can carry a list, but that proves nothing without a signature. A hash of the binary cannot be inside the same binary. zstd would be the first dependency | **Add later, small**: an uncompressed section with the digest of `build.json`. Reject zstd. S |

## 8. "Leave out" lists

| The text leaves out | Crank |
| --- | --- |
| MLIR and LLVM as C++ libraries | Agreed. Crank uses Clang as a program and has its own Wasm emitter |
| Lifetime annotations | Agreed and met: origins are inferred |
| Coloured async | Agreed ([concurrency-design](concurrency-design.md)) |
| Implicit destructors | **Not agreed.** `Cleanup`, automatic release and one destruction order are decided and shipped. Removing them would bring leaks back |
| Inheritance, garbage collection, virtual calls by default | Agreed; `dyn` stays explicit if it comes |

## 9. Dangerous if copied as written

1. **`restrict` "on every mutable parameter and slice"**: wrong for exports called from C without a promise, and for
   read-only references to atomic cells. It is a silent wrong result, not a crash.
2. **Copy elision "only when alias mutation is possible"** hides a rule in the backend that four backends must repeat.
3. **`@kernel`**: numbers and traps that differ by device break the main promise of one result everywhere.
4. **Raw relative offsets**: an address without an owner, which lock 1 forbids.
5. **An SBOM that "statically proves" capabilities**: false as soon as `extern` or `unsafe` is used.

## 10. Questions for the owner

| # | Question | Recommended answer |
| --- | --- | --- |
| Q1 | May Clang Wasm use vector instructions by default? Old engines then refuse the module | **Yes, if a quiet CI run shows a gain and no loss above the count gate**, with `--wasm-simd off`. numerics-design planned the flag only for modules with `base:simd`; change that line. Direct Wasm stays without |
| Q2 | Take `restrict` on slices off the near list, where direction item 4 and the ROADMAP had it? | **Decided 2026-12-14: yes, later.** Condition: a benchmark loses to C and the cause is that Clang cannot rule out overlap. Gain so far: at most 0.03% on eight programs, as one C unit (E3). Risk: C callers, and references to atomic cells (section 9) |
| Q3 | Should `Pool` handles shrink from 24 to 16 bytes, with 32-bit slot and generation? | **Yes.** A pool then holds at most 2^32 slots, as `Slab` does. Keep the pool id |
| Q4 | Is an SBOM wanted before the first release? | **Only the facts** (`build.json`) now; the CycloneDX writer when somebody outside asks |
| Q5 | Does a program with columns join the showcases? | **No** before F18 is met; then a small particle or table program decides `Columns(T)` |

## Experiments

Machine: Linux x86-64, 16 threads, load above 20 during the work, Clang 22.1.8, Node 25.1.0. **Times are direction
only; instruction counts are steady.** `X` is a scratch directory, `crank` is `python3 crank.py`, and
`COUNT` is `python3 crank_lang/tooling/native_instruction_profile.py`. Nothing here is in the repository.

**E1. Are plain loops vectorised?** `vec.crk` has eight exports: `scale` (`for mut v in out`), `triad`
(`out[i] = left[i] * 3.0 + right[i]` after two length asserts), `triad_unasserted`, `copy_xor`, `sum_wide`
(`i32` into `i64`), `sum_narrow`, `newlines`, `largest`.

```sh
crank build vec.crk --target native --release --native-artifact static -o $X/vec
clang -std=c11 -O3 -ffp-contract=off -Rpass=loop-vectorize -Rpass-missed=loop-vectorize -c module.c
objdump -d --no-show-raw-insn --disassemble=triad_unasserted m.o
```

All eight have a vector loop. `triad` has no index check in `module.c`.
`triad_unasserted` keeps two `uni_index` calls in C; Clang computes the smallest of the three lengths, tests for
overlap, runs a vector loop, and leaves a checked loop for the rest. For the two checked sums the loop that stays
scalar is the second, checked copy. tests/test_length_and_sum_facts.py holds most of this in CI.

**E2. Can safe code pass overlapping `mut` slices?** 18 small programs with `crank run`, 15 refused. Refused: the same buffer twice
(E112), a live view (E172), `b[0..2]` with `b[n..4]` (E112), two `mut` ranges that overlap (E112), `rows[i]` with
`rows[j]` (E112), a record that holds a view (E112), a loop element with its array (E112), a closure that captured the
array, whole or for a range (E112), and, after `a = b` between two `mut` parameters, `g(mut a, b)` in four forms and a
write under a view, with and without the redirect (E172). Accepted, correctly: literal ranges `b[0..2]` and `b[2..4]`, which do not overlap, and `a = b` alone.
A redirect inside a callee does not reach the caller. Not tested: `unsafe` code and tasks on threads. This is evidence, not a proof.

**E3. What do split slices and `restrict` gain?** A scratch copy of the compiler marked each slice parameter as `mut` or
read-only in the emitted C. A script rewrote `module.c`: each function takes `(T *p, uni_u64 len)`, with
`restrict` on `mut` ones or on all pointers, and rebuilds the slice as its first statement. Outputs were compared with
the expected ones; all agreed.

```sh
crank build $SRC --target native --release --native-lto none --native-artifact exe -o $X/p
clang -std=c11 -O3 -ffp-contract=off -fno-fast-math variant.c -lm -pthread
$COUNT ./variant --input medium-input --json
```

User instructions, medium input of tools/bench/benchmark_programs.py:

| Program | today | split | split, `mut` restrict | all pointers restrict |
| --- | ---: | ---: | ---: | ---: |
| expressions | 1,461,224 | 1,461,224 | 1,461,275 | 1,461,224 |
| packets | 1,119,877 | 1,119,873 | 1,119,877 | 1,119,874 |
| nbody | 6,746,663 | 6,746,663 | 6,746,664 | 6,746,664 |
| binary-trees | 154,584,816 | 154,584,884 | 154,584,844 | 154,584,798 |
| word-count | 23,684,370 | 23,684,871 | 23,685,348 | 23,476,443 |
| json | 3,858,242 | 3,856,657 | 3,857,452 | 3,853,887 |
| sort | 24,547,393 | 24,546,556 | 24,553,106 | 24,547,494 |
| group-by | 41,196,413 | 41,187,052 | 41,186,685 | 41,029,139 |

This is one C unit (`--native-lto none`). The default release build uses ThinLTO, which also inlines across modules; it was
not measured here. The same loops as exports, called 50 million elements in total by a C driver, instructions per element
(`$COUNT ./bin --json t N 1`, divided by 5e7):

| Loop, elements per call | plain C | today | `mut` restrict |
| --- | ---: | ---: | ---: |
| triad, 4 | 13.25 | 19.25 | 16.25 |
| triad, 16 | 5.63 | 7.13 | 6.50 |
| triad, 64 | 3.85 | 4.22 | 4.07 |
| triad, 1,024 | 3.29 | 3.31 | 3.30 |
| no asserts, 4 | 12.25 | 25.00 | 25.00 |
| copy_xor, 4 | 12.50 | 16.50 | 15.25 |
| copy_xor, 1,024 | 1.16 | 1.18 | 1.17 |

Times of this table were too noisy to use.

**E4. Counts from emitted code.** A script read `module.c` and `module.layouts.json` of E3 and of
`crank build applications/log_summary/main.crk` and `applications/config_check/main.crk` with the same flags.

| Program | `uni_index` sites | element accesses | by-value records over 16 bytes | all parameters |
| --- | ---: | ---: | ---: | ---: |
| nbody, binary-trees | 0 | 32, 5 | 1, 0 | 17, 10 |
| packets, json, sort | 2, 5, 9 | 8, 21, 23 | 0 | 6, 38, 11 |
| expressions, word-count, group-by | 13, 21, 26 | 16, 32, 38 | 0 | 12, 39, 42 |
| log_summary | 111 | 250 | 12 | 420 |
| config_check | 93 | 121 | 21 | 335 |

Sites count text, not how often a check runs. Layouts (native, struct-shaped, buffers and slices included in the total): one of 198 in the
two applications has avoidable padding, `Cursor`, 104 to 96 bytes.
Copies: `clang -std=c11 -O2 -ffp-contract=off -fno-inline -c module.c`, then `nm -S --size-sort`, grouped by name
without the hash. Two functions of one name in different modules also count, so it is an upper limit. Text size from
`size program`: 30,486 and 31,975 bytes.
Build time: `crank profile applications/log_summary/main.crk --compiler`: 7,675 ms in total, 1,818 ms in native compilation (one run, busy machine).

**E5. Rows against columns.** `rows_step`: `for mut p in all { p.x = p.x + p.speed * 0.01 }` on an `extern "C" type`
of eight `f64`. `columns_step`: the same on two slices. Static library, C driver, best of seven, 40 million elements.

| Rows | rows: ns, instructions | columns: ns, instructions |
| --- | --- | --- |
| 1,000 | 1.52, 6.03 | 0.50, 3.33 |
| 100,000 | 11.53, 6.01 | 0.63, 3.26 |

A record of three `Buffer` fields with the same loop is vectorised too (`-Rpass=loop-vectorize` on its `module.c`).

**E6. Wasm vectors.** `module.c` of `crank build vec.crk --target wasm --release` compiled with the flags of the compiler and
`--export-all`, with and without `-msimd128`; Node, 4,096 elements, best of nine, ns per element.

| Loop | Clang Wasm today | with `-msimd128` | Direct Wasm |
| --- | ---: | ---: | ---: |
| triad | 2.58 | 1.27 | 3.06 |
| copy_xor | 4.34 | 0.63 | 2.02 |
| sum_wide | 1.63 | 0.86 | 4.65 |
| largest | 2.05 | 0.59 | 2.67 |
| newlines | 2.14 | 2.92 | 4.80 |

Today's command gives no vectorised loop, the flag gives nine. Whole programs through
tools/bench/benchmark_programs_wasm.mjs, `guest_ms`, 15 runs in turn, best and median, today then with the flag:
word-count 25.4, 39.9 then 24.4, 31.7; sort 25.3, 35.5 then 24.4, 35.3; group-by 38.3, 75.7 then 52.2, 60.1. An earlier round of seven had
word-count and sort slower and group-by faster. The other five changed by under 0.6 ms. **Undecided**: it needs a quiet machine.

**E7. Is a build reproducible?** `crank build applications/log_summary/main.crk --target both --release --native-artifact exe`
into two directories, then `sha256sum`. Equal: `module.c`. Different: `program` and `module.wasm`. `strings` shows
the output path from the debug information. Twice into the same directory: equal. Without its debug sections
(`llvm-strip`) the Wasm file is equal; the native one still differs, at least in its build id. `module.c` compiled in both directories with
`-ffile-prefix-map=$PWD=.`: equal. The default ThinLTO build was not tried with the flag. [tooling-design](tooling-design.md) expected this failure and names the fix.

**E8. Records in calls.** `by_value(big: Big, ...)` with 40 bytes is `uni_type_3 arg_big`; `by_ref(big: ref Big, ...)`
is `const uni_type_3 *arg_big`. `{ a: u8, b: i64, c: u8, d: i32, e: u8 }` has offsets 0, 8, 16, 20, 24 and size 32.

**E9. Forgotten resources.** `let f = try fs.open_read(files, "x")` without a close: E331. examples/arena-buffers.crk:
`uni_arena_destroy` is emitted on each exit of `exercise`.

**E10. Branches.** `clamp` and `pick` written with `if`, built with `--release`: `objdump` shows `cmovl`, `cmovl` and
`cmove`, and no jump.
