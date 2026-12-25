# Parity audit: Crank against C, Rust, Go and Zig

> This is a historical inventory. For current coverage, see the
> [feature matrix](production-readiness.md) and [roadmap](../../ROADMAP.md#where-the-language-stands).

Status: audit, 2026-12-10. Docs only; nothing here changes the compiler.
Base: `origin/dev` at 0ed0b9b ("feat(traits): add generic impls, defaults and
supertraits (#86)"). Branch `docs/parity-audit`.

This is a feature-by-feature table. It complements
[docs/status/language-gaps.md](language-gaps.md) (branch `docs/language-gaps`), which is
the inventory by area with decided rules for gaps no design covers; this
document does not repeat those rules, it points at them as `GAPS 4.n`.

## Evidence

- **Crank, `dev` column**: read from `SPEC.md`, `core/` and `docs/` at
  0ed0b9b in the worktree `.worktrees/docs/parity-audit`.
- **Crank, branch column**: the branch list is
  `git branch -a --format='%(refname:short) %(objectname:short) %(subject)'`
  run at 21:44 UTC on 2026-12-10, restricted to `feat/`, `perf/` and `docs/`
  local branches. What a branch does is taken from its non-merge `feat`
  commit subjects (`git log --no-merges origin/dev..BRANCH`) and from the
  status line of the design document it adds
  (`git diff --name-only --diff-filter=A origin/dev...BRANCH -- docs core`).
  A branch row says "on branch", never "works": no branch was built or tested
  for this audit.
- **Competitor columns**: from the languages' reference documentation as
  known to the author (C17/C23, Rust 1.8x stable, Go 1.2x, Zig 0.13/0.14).
  **Not re-fetched for this audit.** docs/status/language-gaps.md section 5 lists the URLs
  that were fetched on 2026-12-10; any competitor statement used to make a
  decision must be checked there first.
- **Effort** is an **estimate**, not a measurement, in worker-days for one
  worker on the prototype compiler, including tests on all four engines
  (interpreter, native C, Clang Wasm, Direct Wasm):
  S = up to 1 day, M = 2-5 days, L = 1-3 weeks, XL = more than 3 weeks.

## Rules every design here follows

These come from the owner and are not reopened:

1. **One failure rule.** Every fallible operation is `try` at the line where
   it can fail. No sticky or deferred failure (evidence cited by the owner:
   `perf/slab-reserve-proof` d70cb4f).
2. **One memory bound**: `--memory-limit <bytes with units>` on all backends;
   `--wasm-memory-pages` stays as an alias (`feat/memory-limit`).
3. **Qualified calls**: `module.function(value)`, never `value.method()`.
4. **Module layout** (2026-12-10): `base:` freestanding runtime (no OS),
   `core:` stdlib on `base:`, `vendor:` audited, content-pinned C/Wasm
   wrappers. Named roots by CLI or config, no registry. File = module, private
   by default, `export` to publish. **No implicit allocator context**:
   allocators and capabilities are explicit arguments. Existing
   `core/*.crk` files are not moved; new modules are named so they map onto
   these collections.
5. **Zero cost when unused** and **naming with no hidden intent** (ROADMAP.md).

## Status marks

| Mark | Meaning |
| --- | --- |
| **dev** | on `origin/dev` at 0ed0b9b |
| **br** `name` | implemented on that local branch, not merged, untested here |
| **des** `name` | design document on that branch, no implementation |
| **none** | neither code nor design |
| **no (decided)** | a deliberate non-goal, with the rule that replaces it |
| G*n*, S*n*, T*n* | the gap entry in section 4 |

## 1. Language

| # | Feature | C | Rust | Go | Zig | Crank dev | Crank branches | Gap |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| L1 | Generics | no (macros, `_Generic`) | yes, monomorphised, trait bounds | yes, type parameters with constraints, dictionary/GC-shape lowering | yes, `comptime T: type` | **dev**: `comptime T: Type` functions and data, specialised per use, 256-instance cap (SPEC.md "Concrete generic data") | **br** `feat/generics-g1` (infer omitted comptime arguments), `feat/generics-g2` (`comptime usize` on records/enums) | G1 |
| L2 | Traits / interfaces, static dispatch | no | yes | interfaces (dynamic only) | duck-typed `comptime` | **dev**: static traits, generic impls, defaults, supertraits, associated functions, coherence and orphan rule (SPEC.md "Static traits", #86) | **br** `feat/mut-returns` (impls must match a `mut` return) | none |
| L3 | Trait objects / dynamic dispatch | function-pointer structs by hand | `dyn Trait` | interface values | by hand (`*anyopaque` + vtable) | **none** | **des** `docs/generics-design` G3 (`ref dyn Trait`, one trait per view, lean vtable), `docs/design-traits` 2.5 | G2 |
| L4 | Function values | function pointers | `fn` pointers | func values | function pointers | **none** | **br** `feat/function-values` (non-capturing, all backends) | G3 |
| L5 | Closures | no | yes (`Fn`/`FnMut`/`FnOnce`) | yes, GC-allocated | no | **none** | **br** `feat/closures`, `feat/closures-two-word` (slices 1-2: `ref fn`, `mut` captures), `feat/closures-escaping` (slice 3, `own fn` with arena environment), `feat/parallel-alloc` | G3 |
| L6 | Sum types | tagged unions by hand | `enum` with tuple and struct variants | no (interfaces + type switch) | `union(enum)` | **dev**: enums, one payload type per variant, exhaustive `match` (SPEC.md "Enums") | **br** `feat/qualified-patterns` (qualified variant patterns) | G4 |
| L7 | Pattern matching | `switch` on integers | full patterns, guards | `switch`, type switch | `switch` with ranges, captures | **dev**: `match` statement over one enum, no wildcard, literal or nested pattern | none | G4 |
| L8 | Optional type | `NULL` | `Option<T>` | `nil` | `?T` | **none** (each library invents one) | **des** `docs/design-stdlib` (`Option(T)`) | G5 |
| L9 | Tuples / multiple returns | no | tuples | multiple results | anonymous structs | **no (decided)**: return a named record (GAPS 4.3) | none | G4 (destructuring only) |
| L10 | Slices and views | pointer + length by hand | `&[T]`, `&mut [T]` | slices (GC) | `[]T` | **dev**: `[]T` read-only views with origins, owning buffers, proven bounds-check elision (SPEC.md "Read-only views", "Proven check elision") | **br** `feat/stored-views`, `feat/fallible-views` (views in records), `feat/field-borrows` (disjoint field borrows) | none at parity level |
| L11 | Strings | `char*`, no encoding | `str`/`String`, UTF-8 | `string`, bytes, UTF-8 by convention | `[]const u8` | **dev**: `str` UTF-8 literal type, `core/utf8.crk` validation, `core/text.crk`, `core/byte_builder.crk` | **br** `feat/str-bytes` (`str` as `[]u8` view), `feat/text-intern` (`core/text_builder.crk`, `core/text_intern.crk`), `feat/iteration` (`core/code_points.crk`) | G6 |
| L12 | Iterators | no | `Iterator` trait + adapters | range-over-func (1.23) | by convention (`next()`) | **dev**: `for` over built-in sequences only | **br** `feat/iteration` (slices 1-5: trait-based `for item in PLACE`), `feat/generic-for-mut`, `feat/itermut-map` | G7 |
| L13 | Compile-time evaluation | preprocessor, `constexpr` (C23, objects only) | `const fn`, const generics | constants only | `comptime` (general) | **dev**: affine integer `comptime` forms and `where` intervals; general execution rejected (SPEC.md:81) | **br** `feat/static-tables` (module constant arrays as read-only tables) | G8 |
| L14 | Error handling | return codes, `errno` | `Result<T, E>` + `?` | `error` values | error unions `!T` + `try`, error return traces | **dev**: `E!T` with error enums, `include`, `try` at the failing line; no string errors | **br** `feat/typed-errors` (typed error unions, `main` may return one); **des** `docs/typed-errors-design` | G9 |
| L15 | defer / cleanup | no (`goto` cleanup) | `Cleanup` (RAII) | `defer` (function scope) | `defer`, `errdefer` | **dev**: last-use destruction of owners, `defer` of a void call | **br** `feat/cleanup-s1` (user `Cleanup` on every engine, W330); **des** `docs/cleanup-design` | G10 |
| L16 | Ownership and borrow checking | no | yes | no (GC) | no | **dev**: affine owners, borrows, origins (SPEC.md "Ownership") | **br** `feat/owned-elements`, `feat/field-borrows` | none (Crank leads C, Go, Zig) |
| L17 | Integer types and overflow | UB on signed overflow | trap in debug, wrap in release | wrap | trap in safe modes, `+%` wrap | **dev**: i32, i64, u8, u32, u64, usize, f32, f64; overflow traps; `u64` wrapping add/mul only | **br** `feat/numerics-n1` (`base:int`: checked, saturating, carry, wide multiply, byte swap, `float.sqrt`); **des** `docs/numerics-design` (i8/i16/u16) | G11 |
| L18 | unsafe and raw pointers | everything | `unsafe`, raw pointers | `unsafe.Pointer` | pointers, `@ptrCast` | **dev**: `unsafe` authorises foreign calls only | **br** `feat/unsafe-u1` .. `feat/unsafe-u5` (raw pointers, `base:ptr`, pointer arrays, bookkeeping skipped without raw pointers); **des** `docs/design/unsafe-model-design.md` on `feat/unsafe-u5` | G12 |
| L19 | C FFI | native | `extern "C"`, bindgen | cgo | `@cImport`, `extern` | **dev**: native scalar C imports and `[]u8` (SPEC.md "Native scalar C imports") | **br** `feat/unsafe-extern`, `feat/unsafe-extern-2` (C structs by value, declared field names); **des** `docs/interop-design` | G13 |
| L20 | Atomics | `<stdatomic.h>` | `std::sync::atomic` | `sync/atomic` | `@atomicLoad` etc., `std.atomic.Value` | **none** | **br** `feat/atomics-s1`, `feat/atomics-s2` (`base:atomic` cells, orderings to C11), `feat/kernel-k3` (compiler builtins on native); **des** `docs/design/atomics-design.md` | G14 |
| L21 | Threads / tasks | pthreads, C11 threads | `std::thread`, scoped threads | goroutines | `std.Thread` | **none**; runtime single-threaded | **br** `feat/parallel-tasks`, `feat/parallel-tasks-2` (task scopes, cancellation tokens, native thread pool for effect-free spawns), `feat/tasks-c1-on-dev` (`time.Clock`, scope deadlines); **des** `docs/concurrency-design` | G15 |
| L22 | Channels | no | `std::sync::mpsc` | built-in, `select` | no (library) | **none** | **des** `docs/concurrency-design` P7: SPSC deferred to a later `core:sync` slice | G16 |
| L23 | SIMD | intrinsics headers, vector extensions | `std::arch`, `std::simd` (unstable) | none in the language (assembly) | `@Vector` | **none**; Direct Wasm rejects SIMD opcodes | **des** `docs/numerics-design` section 7 (`base:simd` `Vector(T, N)`) | G17 |
| L24 | Inline assembly | compiler extension | `asm!` | Go assembler files | `asm volatile` | **none** | **des** `docs/kernel-suitability` 3.7 (analysis only) | G18 |
| L25 | Freestanding / no runtime | yes | `#![no_std]` | no (runtime required) | yes | **dev**: `--profile freestanding` on Wasm (docs/reference/freestanding.md) | **br** `feat/kernel-k0` (native freestanding object), `feat/kernel-k2` (`arena_from_address`) | G19 |
| L26 | Allocators | `malloc` | global allocator, `allocator_api` unstable | GC | explicit `Allocator` arguments | **dev**: arenas, pools, slabs and ids, allocation domains, borrowed allocator authority | **br** `feat/explicit-host-alloc`, `feat/memory-limit` (`--memory-limit`) | none (parity with Zig) |
| L27 | Conditional compilation | `#if` | `cfg` | build tags, `_GOOS` files | `if (builtin.os...)` at comptime | a file per target, `name.native.crk` and `name.wasm.crk` (E297-E299) | by target only, not by system or profile | G20 |
| L28 | Constants and statics | `const`, globals | `const`, `static` | `const`, package vars | `const`, `var` | **dev**: no mutable globals; constants partial | **br** `feat/static-tables`; **des** GAPS 4.2 | G8 |
| L29 | Operator overloading | no | via traits | no | no | **no (decided)**: D1-1, operators never call user code | none | none |
| L30 | Exceptions, GC, inheritance, implicit conversions | no | no | GC yes | no | **no (decided)**: docs/status/language-gaps.md section 1 non-goals | none | none |
| L31 | Reflection / type info | no | `Any`, `TypeId` | `reflect` | `@typeInfo` | **none** | `= derive` named as not provided (SPEC.md:1058) | G21 |
| L32 | Variadic functions | `...` | macros only | `...T` | tuples via `anytype` | **no (decided)**: pass a `[]T`; C variadics through `vendor:` wrappers | none | none |

## 2. Standard library

| # | Feature | C | Rust | Go | Zig | Crank dev | Crank branches | Gap |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| S1 | Formatted output, interpolation | `printf` (unchecked) | `format!`, checked at compile time | `fmt.Printf` (vet-checked) | `std.fmt.format`, checked at comptime | **dev**: `print` of one supported value | **br** `feat/format-f1-on-dev` (`core/format_digits.crk`), `feat/format-f2` (`core/format.crk`, fmt-mixed C twin), `feat/float-format`, `feat/print-floats`, `perf/float-ryu` (shortest round-trip floats); **des** `docs/text-format-design` 4.6 (checked format strings as sugar over the builder) | S1 |
| S2 | Sorting | `qsort` | `sort`, `sort_unstable`, `sort_by` | `slices.Sort`, `sort` | `std.sort.pdq`, `block` (stable) | **none** (no sort function in any `.crk` file on any local branch, by `git grep` for `fn sort`, `fn insertion_sort` and `fn quicksort`) | none | S2 |
| S3 | Searching | `bsearch` | `binary_search` | `slices.BinarySearch` | `std.sort.binarySearch` | **none** | none | S2 |
| S4 | Hashing | none | `Hash` trait, SipHash default, `BuildHasher` | `hash/maphash` (seeded) | `std.hash`, `autoHash`, Wyhash | **dev**: `hash_bytes_unstable`, seeded multiply-mix with a fixed default seed (docs/design/keyed-hash.md); key policies | **br** `perf/open-map` (open addressing) | S3 |
| S5 | Hash map and set | none | `HashMap`, `HashSet` | `map` built-in | `std.HashMap`, `ArrayHashMap` | **dev**: `core/map.crk`, `core/set.crk`, `core/key_map.crk`, `core/key_set.crk` | **br** `perf/open-map`, `perf/map-arena-keys`; **des** `docs/borrowed-key-map` (`core/span_map.crk`) | none at parity level |
| S6 | Growable list | none | `Vec` | slices + `append` | `ArrayList` | **dev**: owning buffers, `core/owned_list.crk`, `core/fixed_buffers.crk` | **br** `feat/buffer-append` | none |
| S7 | Deque, heap, ordered map | none | `VecDeque`, `BinaryHeap`, `BTreeMap` | `container/heap`, `container/list` | `PriorityQueue`, `Treap` | **none** | none | S4 |
| S8 | Handles, pools, slabs | none | crates (`slab`, `slotmap`) | none | `MemoryPool` | **dev**: slabs and ids, `core/pool.crk` | **br** `feat/generational-pool` (non-recycled identity tokens); **des** `docs/design-handles` | none (Crank leads) |
| S9 | Byte and text building | `snprintf` | `String`, `Write` | `strings.Builder`, `bytes.Buffer` | `ArrayList(u8).writer()` | **dev**: `core/byte_builder.crk`, `core/arena_text.crk` | **br** `feat/text-intern` (`core/text_builder.crk`, interning) | S1 |
| S10 | Unicode | none | `char`, `chars()` | `rune`, `unicode` | `std.unicode` | **dev**: `core/utf8.crk` (validation) | **br** `feat/iteration` (`core/code_points.crk`), `perf/codepoint-step` | S5 |
| S11 | Files and streams | `stdio` | `std::fs`, `std::io` | `os`, `io` | `std.fs`, `std.io` | **dev**: `read_stdin`/`write_stdout`, `core/io.crk` | **br** `feat/host-capabilities`, `feat/host-io` (`core/host.crk`, `core/fs.crk`), `feat/explicit-host-alloc` (allocator explicit in reads), `feat/phase2-exhaustion` | none once merged |
| S12 | Arguments, environment | `argv`, `getenv` | `std::env` | `os.Args`, `os.Getenv` | `std.process.args` | **none** (`main` takes no arguments) | **br** `feat/os-args` (`os.args`, `os.env` intrinsics) | S6 |
| S13 | Time and clocks | `time.h` | `std::time` | `time` | `std.time` | **none** | **br** `feat/tasks-c1-on-dev`, `feat/tasks-host` (`time.Clock` from the `Host` capability) | none once merged |
| S14 | Random numbers | `rand` (weak) | crate `rand`; `getrandom` | `math/rand/v2`, `crypto/rand` | `std.Random`, `std.crypto.random` | **none** | none; **des** GAPS 4.5 (`host.random` token) | S7 |
| S15 | Processes | `system`, `fork` | `std::process::Command` | `os/exec` | `std.process.Child` | **none** | none; GAPS 4.5 names `host.exec` | S8 |
| S16 | Networking | sockets (POSIX) | `std::net` | `net`, `net/http` | `std.net`, `std.http` | **none** | none; GAPS 4.5: waits for concurrency | S9 |
| S17 | Synchronisation (mutex, condition, once) | pthreads | `Mutex`, `RwLock`, `Condvar`, `OnceLock` | `sync` | `std.Thread.Mutex` etc. | **none** | none | S10 |
| S18 | Float maths | `math.h` | `f64::sin` etc. | `math` | `std.math` | **dev**: IEEE operators | **br** `feat/numerics-n1` (`float.sqrt`) | S11 |
| S19 | Parsing numbers from text | `strtol`, `strtod` | `str::parse` | `strconv` | `std.fmt.parseInt`, `parseFloat` | **dev**: in `core/config*.crk` for its own format only | none | S12 |
| S20 | Serialisation (JSON etc.) | none | crate `serde` | `encoding/json` | `std.json` | **dev**: `core/config.crk` (own format, docs/reports/config-format.md) | none | S13 |
| S21 | Wasm system interface | n/a | `wasm32-wasip1/2` targets | `GOOS=wasip1` | `wasm32-wasi` | **dev**: own host ABI (HOST-ABI.md) | **br** `feat/wasi-p1` (`--wasi` emits WASI preview 1 command modules) | none once merged |

## 3. Tooling

| # | Feature | C | Rust | Go | Zig | Crank dev | Crank branches | Gap |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| T1 | Driver command | `cc` | `cargo` | `go` | `zig` | **dev**: `crank run/check/test/build/...` | **br** `feat/crank-cli` (`crank` with `dev` and `env`); **des** `docs/tooling-design` T1 | T1 |
| T2 | Build system | make, CMake | Cargo + `build.rs` | `go build`, no scripts | `build.zig` | **dev**: whole-program `build`, native incremental units (docs/internals/native-incremental.md), `--release`, `--native-lto` | **br** `perf/release-incremental`; **des** `docs/tooling-design` T2 (`crank.toml`, collection roots), T6 (profiles) | T2 |
| T3 | Package manager | none | Cargo + crates.io | modules + proxy, `go.sum` | `build.zig.zon`, content hashes, no registry | **none** | **des** `docs/tooling-design` T4-T5 (`crank.lock`, `vendor:` pinning, offline); `feat/collections` (named roots) | T3 |
| T4 | Tests | none (frameworks) | `#[test]`, `cargo test`, doc tests | `_test.go`, `go test`, benchmarks, fuzzing | `test` blocks, leak-checking allocator | **dev**: `test "name" { }`, `crank test --backend all` | **br** `feat/crank-cli` (test blocks lowered only for `test`); **des** GAPS 4.8, `docs/tooling-design` T7-T8 | T4 |
| T5 | Fuzzing and benchmarks of user code | libFuzzer | `cargo fuzz`, `criterion` | `go test -fuzz`, `-bench` | `std.testing.fuzz` (0.14) | **none** (the benchmark gate is for the compiler) | **br** `feat/uni-profile` (`crank profile`, native instruction counts) | T4 |
| T6 | Formatter | clang-format | rustfmt | gofmt | `zig fmt` | **none** | **br** `feat/formatter` (`crank fmt`) | none once merged |
| T7 | Language server | clangd | rust-analyzer | gopls | zls | **none** | **br** `feat/crank-lsp` (`crank lsp`: diagnostics, navigation, hover, rename, completion, formatting), `feat/crank-lsp-2` | none once merged |
| T8 | Debugger support | DWARF | DWARF + pretty printers | DWARF + Delve | DWARF | **dev**: `#line` in debug builds of native code and Clang Wasm, so gdb names `.crk` lines | **none** | T5 |
| T9 | Documentation generator | Doxygen | rustdoc | go doc | `zig build-lib -femit-docs` (autodoc) | **none**; `//` comments only | **des** `docs/design-tooling` section 5 (per docs/status/language-gaps.md 3.11) | T6 |
| T10 | Profiling | perf, gprof | perf, `cargo flamegraph` | pprof | perf, Tracy | **dev**: compiler profiling (docs/guides/profiling.md, docs/guides/compiler-profile.md) | **br** `feat/uni-profile` | T4 |
| T11 | Sanitizers | ASan, UBSan, TSan | Miri, sanitizers | race detector | safety checks in Debug/ReleaseSafe | **dev**: checked semantics (traps) | **br** `feat/kernel-k0` (UBSan, reproducible C), `feat/parallel-alloc` (TSan) | none |
| T12 | Cross-compilation | per toolchain | `--target` + rustup | `GOOS`/`GOARCH` | `-target`, bundled libc | **dev**: native64 and wasm32 only | none; **des** GAPS 4.7 (tier 1 triples) | T7 |
| T13 | Self-hosted compiler | yes | yes | yes | yes | **none** (Python) | **br** `feat/selfhost-lexer`, `feat/selfhost-parser`, `feat/selfhost-s0`, `feat/selfhost-s1` (checker, Wasm encoder), `feat/selfhost-s1-emit`; **des** `docs/fast-compiler` | T8 |
| T14 | Deprecation and stability | none | editions, `#[deprecated]` | Go 1 promise | none before 1.0 | docs/guides/versioning.md policy only | **des** GAPS 4.9 (`deprecated(...)`, W700) | T9 |

## 4. Gaps: what competitors offer, minimal Crank design, effort

Each entry gives the competitor baseline, the smallest design consistent with
SPEC.md and the rules above, and an effort **estimate**. Where a design
document already exists, the entry records only what is still missing after
it and the branches already on it. Diagnostic codes are not allocated here;
the ranges come from the owning design or from docs/design/design-order.md.

### 4.1 Language

**G1. Generic inference and integer parameters.** Rust, Go and Zig infer type
arguments at call sites; Rust and Zig take integer parameters.
*Design:* merge `feat/generics-g1` then `feat/generics-g2` as they stand
(docs/design/generics-design.md G1-G2): inference from call arguments only, all-or-nothing,
exact match, so a call never changes meaning when an overload is added.
*Effort:* S (review and merge; code exists).

**G2. Trait objects.** Rust `dyn Trait`, Go interface values.
*Design:* docs/design/generics-design.md G3 as written: `ref dyn Trait` / `mut dyn Trait`
are views (two words: data, table), created explicitly with
`dyn(Trait, value)`, so a reader sees the indirect call. One trait per view,
no upcast in the first slice, no owning `dyn` (an owning one would need a
size-erased allocation; use `Pool`/`Handle` plus a `dyn` view instead).
Calls stay qualified: `Shape.area(s)` where `s: ref dyn Shape`. Zero cost
when unused: no table is emitted for a type never converted.
*Effort:* L (checker, table layout on four engines, Direct Wasm
`call_indirect`).

**G3. Function values and closures.** Rust closures, Go func literals; C and
Zig have function pointers only.
*Design:* the branches implement docs/design/closures-design.md: `ref fn` (borrowed,
specialised like a literal when the callee is known), `mut` captures, and
`own fn` whose environment lives in an arena the caller names, so no hidden
allocation. Remaining after the branches: closures crossing a `spawn`
(docs/design/closures-design.md 3.6) and C callbacks (docs/design/generics-design.md G6), which need G13.
*Effort:* M to merge `feat/function-values` and the closure branches in
order; L for tasks and C callbacks.

**G4. Sum types and patterns.** Rust and Zig have struct-like variants,
wildcards, ranges and nested patterns.
*Design:* GAPS 4.1 and 4.3 as decided: final `_` arm, integer/`bool`/`u8`
literal and inclusive range arms, recursive payload patterns, no guards; named-field
variant payloads `Binary { op: Op, left: Id(Expr), right: Id(Expr) }` with
destructuring by field name in `match` and `let`. No tuples.
*Effort:* M (patterns) + M (named-field payloads); both are frontend-only
because they lower to today's tag switch and record payload.

**G5. Optional type.** Rust `Option<T>`, Zig `?T`.
*Design:* one generic enum `Option(T) { none, some(T) }` in `base:option`
(freestanding, no allocation), with `option.unwrap_or(value, fallback)` and
`option.is_some(value)`. No `?T` sugar and no implicit unwrap: absence is a
value, failure stays `E!T` + `try`. Existing ad hoc shapes in `core/` keep
their names until their callers migrate.
*Effort:* S for the type; M to migrate `core/` lookups (not moving files).

**G6. Strings.** Rust and Go have a validated UTF-8 owned string with slicing,
search, split, trim and case-insensitive compare.
*Design:* after `feat/str-bytes` and `feat/text-intern`, add the missing
read-only operations to `core:text` as functions over views:
`text.find(haystack, needle) -> Option(usize)` (absence is not a failure, so
not an error; needs G5); `text.split_once`, `text.trim_ascii`,
`text.starts_with`, `text.slice(s, from, to) -> text.Error!str` (fails at a non-boundary,
`try` at the call). Owned building stays in `text_builder` with an explicit
allocator. No locale-aware case mapping.
*Effort:* M.

**G7. Iterators.** Rust adapters (`map`, `filter`, `zip`), Go range-over-func.
*Design:* `feat/iteration` gives `for item in PLACE` over a trait. Missing:
adapters. Counting loops are `for i in a..b` (SPEC.md, "Range loops"); the
owner chose this over `range.half_open(0, n)` on 2026-12-12, since `a..b`
already means it in slices. A range is not a value. Adapters wait for G3 and are plain generic records
(`iter.Filtered(I, F)`) built by qualified calls; they never allocate.
Labelled `break`/`continue` belong to the iteration design (docs/status/language-gaps.md
3.5).
*Effort:* M for adapters after closures.

**G8. Compile-time evaluation and constants.** Zig runs general code at
compile time; Rust has `const fn`; C23 has `constexpr` objects; Go has
untyped constants.
*Design:* GAPS 4.2: module-level `const NAME: T = expression` from literals,
other constants, checked arithmetic and constructors; no calls, no
allocation, so a constant cannot fail at run time and needs no `try`.
`feat/static-tables` already emits constant arrays as read-only tables and
is the lowering. General compile-time execution stays out until the
self-hosted compiler shows a measured need.
*Effort:* M after `feat/static-tables` merges.

**G9. Typed errors and error context.** Rust `Result<T, E>` with `?` and
`From`; Zig error sets with inferred unions and error return traces; Go
wrapped errors.
*Design:* `feat/typed-errors` implements docs/design/typed-errors-design.md (error enums,
typed unions, `try` needs the same type, `catch` with a binding, `main`
returns a union). Missing: an error return trace. Minimal form: in non-release builds each `try` that propagates appends its
source location to a fixed-size per-thread ring owned by the runtime. It is a
diagnostic only, no program can read it, so it is not an implicit context;
it is printed when `main` returns an error or a test fails. Release builds
compile it out and keep only the error value, as GAPS 4.6 does for traps.
*Effort:* S to merge; M for the trace.

**G10. Cleanup.** Rust `Drop`; Zig `defer` and `errdefer`; Go `defer`.
*Design:* `feat/cleanup-s1` implements user `Cleanup` (docs/design/cleanup-design.md R4).
Missing: `defer` that is not a void call and an error-path-only form.
Minimal: `defer on_error close_file(handle)` runs only when the scope is left
by a `try` propagation, which is the one place a failure leaves a scope;
`defer` bodies may not `try` (a cleanup that can fail is called explicitly
and its result is `try`'d at that line, keeping the one failure rule).
*Effort:* S to merge `feat/cleanup-s1`; M for `defer on_error`.

**G11. Integer types and arithmetic.** C, Rust and Zig have 8-, 16- and
128-bit integers, wrapping/saturating/checked forms and bit intrinsics.
*Design:* `feat/numerics-n1` adds `base:int` (checked returning `number.Error!T`,
saturating, carry, wide multiply, byte swap). Missing: `i8`, `i16`, `u16`
per docs/design/numerics-design.md section 4 (needed for C layouts, G13), and
`int.count_ones`, `int.leading_zeros`, `int.rotate_left`. No 128-bit type;
`int.mul_wide` returns a named record `Wide { high: u64, low: u64 }`.
*Effort:* S to merge; M for narrow integers on four engines.

**G12. Unsafe memory model.** Rust has a documented (still evolving) model
and Miri; Zig and C define pointer rules by the standard or reference.
*Design:* `feat/unsafe-u1`..`u5` implement `base:ptr` under
docs/design/unsafe-model-design.md. Missing: a checking mode. Minimal: the interpreter
already tracks allocations; extend it to validate raw-pointer provenance and
bounds per access (trap codes R030-R035 already reserved on
`docs/unsafe-model-design`), so `crank test --backend interp` is Crank's
Miri. Zero cost on compiled backends.
*Effort:* S to merge the U branches in order; M for the interpreter checks.

**G13. C interop beyond scalars.** Zig imports C headers directly; Rust uses
bindgen; Go uses cgo.
*Design:* keep the compiler free of a C parser. A tool `crank bind
header.h --out vendor/name.crk` (driven by clang's JSON AST dump) writes an
`extern "C"` wrapper file that a human audits and commits; `crank.lock`
pins its content hash, which is exactly the `vendor:` rule. Struct layouts
come from `feat/unsafe-extern`/`-2`. Callbacks follow docs/design/generics-design.md G6.
*Effort:* L for the binder; S per audited wrapper.

**G14. Atomics.** All four competitors have them.
*Design:* merge `feat/atomics-s1`, `feat/atomics-s2` and `feat/kernel-k3`
(`base:atomic` cells with explicit orderings, C11 on native, compiler
builtins). Missing: Direct Wasm lowering (needs the shared-memory profile in
G15) and the interpreter's ordering check.
*Effort:* S to merge; M for Direct Wasm.

**G15. Threads.** Go goroutines; Rust scoped threads; C and Zig OS threads.
*Design:* no raw thread API: docs/design/concurrency-design.md structured
`task_scope` only, which the `feat/parallel-tasks*` branches implement on
native. Missing: a Wasm threads build profile (shared memory + `wasi-threads`
or host workers) and arena lending to one task (lock 6 amendment). A Wasm
build without the profile keeps the sequential executor, so programs stay
correct and pay nothing.
*Effort:* S to merge native; L for Wasm threads.

**G16. Channels.** Go has built-in channels and `select`; Rust `mpsc`.
*Design:* docs/design/concurrency-design.md P7 as decided: `core:sync` SPSC only;
`sync.channel(T, capacity, arena)` returns a record of two distinct owners
`{ sender, receiver }`; dropping the sender closes; no `select`, no
`nil` channel; a send or receive that cannot complete under the current
executor fails at its `try`. MPSC is a later slice once SPSC has counts.
*Effort:* L.

**G17. SIMD.** Zig `@Vector`, Rust `std::arch`, C intrinsics.
*Design:* docs/design/numerics-design.md section 7 S1: `base:simd` `Vector(T, N)` with
qualified operations, lowered to Clang vector extensions on native and Clang
Wasm and to `v128` on Direct Wasm (the code reader must accept SIMD
opcodes). docs/status/language-gaps.md Q4 asks the owner whether SIMD is in scope before
phase 5; the design notes nbody's gap is not SIMD.
*Effort:* L.

**G18. Inline assembly.** C extensions, Rust `asm!`, Zig `asm volatile`;
Go uses separate assembly files.
*Design:* follow Go, not Rust: no assembly in `.crk` source. An assembly
file is a `vendor:` artifact (content-pinned, audited), linked by the
native build and called through `extern "C"` inside `unsafe`. The few
instructions safe code needs (spin-loop hint, fences, cycle counter) become
`base:` intrinsics with defined semantics on every engine. Keeps the
optimiser free of opaque blocks and keeps Wasm and the interpreter whole.
*Effort:* S per intrinsic; M for linking `vendor:` assembly.

**G19. Freestanding native.** C, Rust `no_std` and Zig build kernels.
*Design:* `feat/kernel-k0` (native freestanding object) and
`feat/kernel-k2` (`arena_from_address`) cover the build. Missing: the trap
handler and stack limit from GAPS 4.6 (`trap_handler`, R011,
`--stack-limit`) and the remaining docs/status/kernel-suitability.md section 3 items.
*Effort:* S to merge; M for 4.6.

**G20. Conditional compilation.** C `#if`, Rust `cfg`, Go build tags,
Zig comptime branches.
*Done:* GAPS 4.7: a file per target, `name.native.crk` and `name.wasm.crk`,
with one interface (E299), no `#if`. This is Go's model and
keeps every compiled line checked.
*Effort:* M.

**G21. Reflection and derive.** Rust derive macros, Zig `@typeInfo`, Go
`reflect`.
*Design:* no run-time reflection. `= derive` for the built-in traits only
(`Equal`, `Hash`, `Ordered`, `Debug` from docs/design/text-format-design.md 4.3): the
compiler writes the field-by-field impl as ordinary source that
`crank ast` can show, so nothing is hidden. No user macros.
*Effort:* M.

### 4.2 Standard library

**S1. Interpolated formatting.** Rust `format!` and Zig `std.fmt` check
format strings at compile time; Go checks with `vet`; C `printf` is
unchecked.
*Design:* docs/design/text-format-design.md: digit kernels in `base:format`
(implemented as `core/format_digits.crk`, `core/format_float.crk` on the
format and float branches; they map onto `base:format` without moving
files), a writer over an explicit sink in `core:format`, `Display`/`Debug`
traits, and checked format strings as sugar that expands to qualified
builder calls, e.g. `try format.write(out, "{name}: {count}")` becomes
`try format.text(out, name)`, `try format.text(out, ": ")`,
`try format.u64(out, count)`. Each piece that can fail is a `try` at the
statement that contains the literal (one line, one failure point). The
writer takes its buffer and allocator as arguments; nothing allocates
implicitly. `print` stays the one-value statement.
*Effort:* S-M to merge the kernel branches; L for the checked literal.

**S2. Sorting and searching.** All four have sort; Rust, Go and Zig have
stable and unstable sorts and binary search.
*Design:* a new module `core/sort.crk` that maps onto `base:sort`
(in-place, no allocation, no OS):
`sort.unstable(T, items: mut []T) where T: Ordered` (pattern-defeating
quicksort with insertion sort below 16 elements, heapsort fallback so the
worst case is O(n log n)); `sort.stable(T, items: mut []T, scratch: mut []T)`
(merge sort; the caller passes scratch at least as long as `items`, and a
shorter one traps like an out-of-bounds index, so no hidden allocation); `sort.binary_search(T, items: []T,
key: ref T) -> Option(usize)` (G5). `sort.unstable_by` with a comparator
waits for G3. Comparison goes through the `Ordered` static trait from #86, so it
is specialised and inlined like any call. Benchmarked against `qsort`,
`slice::sort_unstable`, `slices.Sort` and `std.sort.pdq` under the count
gate before merge.
*Effort:* M.

**S3. Hashing.** Rust's `Hash`/`Hasher` with a randomly seeded default;
Go's seeded `maphash`; Zig `autoHash`.
*Design:* `trait Hash { fn hash(value: ref Self, state: mut hash.State) -> void }`
in `core:hash` (`base:hash` for the mixing kernel), impls for built-in
scalars, `str` and `[]u8`, records by `= derive` (G21). The map and set
constructors take the seed as an argument; `main` obtains it once from
`host.random` (GAPS 4.5 item 4) and tests pass a fixed one. The existing
`hash_bytes_unstable` remains the kernel. No global seed.
*Effort:* M (trait and impls); S per collection to accept a seed.

**S4. Deque, heap and ordered map.** Rust `VecDeque`, `BinaryHeap`,
`BTreeMap`; Go `container/heap`; Zig `PriorityQueue`.
*Design:* three new files, each taking its allocator as an argument and
returning `mem.Error!T` from every growing call: `core/ring.crk` (`ring.push_back`,
`ring.pop_front -> Option(T)`), `core/heap.crk` over `Ordered`,
`core/sorted_map.crk` as a sorted array with binary search (B-tree only if
counts show inserts dominate). Names say what they are; no `Deque` alias.
*Effort:* M each.

**S5. Unicode.** Rust and Go iterate code points; Go has `unicode` tables.
*Design:* `core/code_points.crk` on `feat/iteration` covers iteration.
Add `unicode.category` and simple case folding from generated static
tables (`feat/static-tables`); no normalisation in `core:`.
*Effort:* M.

**S6. Arguments and environment.** *Design:* `feat/os-args` adds
intrinsics; under the module layout they must be host tokens, not globals:
`main(host: Host)`, `let args = try env.arguments(host.args, alloc)`
(GAPS 4.5). *Effort:* S to adapt the branch.

**S7. Random.** *Design:* `core:random` with `random.fill(host.random,
bytes: mut []u8) -> random.Error!void` from the OS or WASI, plus a seeded
non-cryptographic generator `random.Xoshiro` in `base:random` whose state
is an ordinary record passed by `mut`. *Effort:* S-M.

**S8. Processes.** *Design:* `core:process`, `process.run(host.exec,
command: []str, alloc) -> process.Error!ProcessResult` (blocking, waits for exit,
captures output into an arena the caller names). No shell string. Not
available in the freestanding profile or plain Wasm. *Effort:* M.

**S9. Networking.** Decided in GAPS 4.5: waits for concurrency. Minimal first
slice after G15: blocking TCP in `core:net` behind `host.net`, each call a
`try`. *Effort:* L.

**S10. Synchronisation.** Rust `Mutex<T>` owns its value; Go `sync.Mutex`
does not. *Design:* Rust's shape, because Crank's ownership can check it:
`sync.Mutex(T)` owns the value; `sync.with_lock(m, f)` lends `mut T` to a
closure for the lock's duration (needs G3), so a guard cannot escape. No
recursive locks, no `RwLock` until counts ask for it. Under the sequential
executor the lock is a no-op. *Effort:* M after G3 and G15.

**S11. Float maths.** *Design:* `base:float` intrinsics for operations the
hardware or Wasm has (`sqrt`, `floor`, `ceil`, `trunc`, `abs`, `min`,
`max`, `copysign`), and `core:math` for `sin`, `exp`, `log` from a
pinned correctly-rounded or documented-error implementation shared by all
engines, so results agree across backends. *Effort:* M.

**S12. Parsing numbers.** *Design:* `text.parse_u64(s) -> text.Error!u64`,
`text.parse_i64`, `text.parse_f64` (the inverse of the shortest
round-trip formatter on `perf/float-ryu`; Eisel-Lemire with a slow
fallback). *Effort:* S for integers, M for floats.

**S13. Serialisation.** *Design:* JSON reader and writer in `core:json`
over views (reader returns views into the input, no copy) and the format
writer (S1). No reflection: records serialise through a `= derive`d trait
(G21). *Effort:* L.

### 4.3 Tooling

**T1. Driver.** *Design:* `feat/crank-cli` plus docs/design/tooling-design.md T1: one
`crank` command, `crank` stays the prototype entry. *Effort:* S to merge.

**T2. Build system.** Zig's `build.zig` is a program; Cargo has
`build.rs`; Go has no build scripts.
*Design:* Go's choice. `crank.toml` is declarative (roots, profiles,
targets, `vendor:` artifacts); there is no build script, because code that
runs at build time with ambient authority is hidden intent. Code generation
is an ordinary Crank program run explicitly and its output committed.
*Effort:* M on top of docs/design/tooling-design.md T2 and T6.

**T3. Package manager.** Go modules and Zig's `build.zig.zon` pin content
hashes; Cargo uses a registry.
*Design:* docs/design/tooling-design.md T4-T5: no registry (owner decision); dependencies
are named roots fetched from a URL or path and pinned by content hash in
`crank.lock`; builds are offline once fetched. *Effort:* L.

**T4. Tests, fuzzing, benchmarks, coverage.** Go and Zig ship all in the
toolchain. *Design:* GAPS 4.8: `--filter`, `test "name" traps index_out_of_bounds`,
explicit test parameters (`alloc: mut Allocator`), leak check through the
counting test allocator, `fn fuzz_NAME(input: []u8) -> E!void` entry points
driven by tooling (libFuzzer on native), `bench_NAME` driven by
`feat/uni-profile` instruction counts, coverage from the existing
instruction profiles. *Effort:* M (selection, traps, parameters) + M (fuzz,
bench).

**T5. Debugger.** Debug builds give source lines, except on Direct Wasm. Missing:
source names and types. Emit C locals under their `.crk` names (prefix only
on collision) and ship a gdb/lldb Python pretty-printer file for `str`,
views, buffers and enums, generated from the layout tables. Direct Wasm gets
a `name` section first, DWARF later. *Effort:* M.

**T6. Documentation.** rustdoc and go doc read comments next to
declarations; doc examples are tests in Rust.
*Design:* `///` comments attach to the next `export` declaration;
`crank doc` renders Markdown per module from the checked AST (signatures as
the checker resolved them); a fenced `crank` block in a doc comment is
compiled and run as a test under `crank test`. docs/design/tooling-design.md line 10
keeps the documentation generator in the `docs/design-tooling` plan.
*Effort:* M.

**T7. Cross-compilation.** *Design:* GAPS 4.7 triples; native cross builds
through clang `--target` and a pinned sysroot per tier 1 target. *Effort:* M.

**T8. Self-hosting.** *Design:* `docs/fast-compiler` and the selfhost
branches; out of scope for parity except that G4 (patterns), G5 (option) and
G8 (constants) are what a compiler in Crank uses most. *Effort:* XL overall.

**T9. Stability.** *Design:* GAPS 4.9 as decided. *Effort:* M.

## 5. Where Crank already leads

Stated with the same evidence limits as section 1. Checked ownership without
GC (vs C, Go, Zig); proven bounds-check elision shared by four engines;
explicit allocators with a single user memory bound on every backend
(`feat/memory-limit`); capability tokens for host access; slabs, ids and
pools with non-recycled identity tokens; a sequential executor that makes
task programs deterministic; differential testing of every program across
an interpreter and three compiled backends.

## 6. Recommended order

By what unblocks most, consistent with docs/status/language-gaps.md section 8:

1. Merge what is implemented (S effort each, mostly review): G1, G11
   (`feat/numerics-n1`), G9 (`feat/typed-errors`), G10
   (`feat/cleanup-s1`), G3 (function values, closures), G7
   (`feat/iteration`), S1 kernels, T6/T7 (`feat/formatter`,
   `feat/crank-lsp`), T5 lines, G14, G15 native, G12 U branches. The queue
   order is the owner's (one PR at a time).
2. Small designs with large reach: G5 option, G4 patterns and payloads, G8
   constants, S2 sorting, S3 hashing.
3. S1 checked format strings, G2 trait objects, S4 collections, T4 tests.
4. G13 binder, T2/T3 manifest and lockfile, G20 per-file targets.
5. Later: G16 channels, G17 SIMD, S9 networking, S13 JSON, G15 Wasm threads.

## 7. Limits of this audit

- No branch was built or tested; "on branch" means commit subjects and
  design status lines say so.
- Competitor statements are from documentation knowledge and were not
  re-fetched; see the evidence section.
- Effort figures are estimates with no measurement behind them.
- SPEC.md:1057-1058 still lists default methods, supertraits and associated
  functions as "not provided yet", while the "Static traits" section above it
  and #86 describe them. This audit follows the section body; the stale
  sentence should be corrected in SPEC.md by whoever owns the traits slice.
- Remote-only branches (`origin/*` without a local branch) were listed but
  not inspected separately; every one inspected here also exists locally.
