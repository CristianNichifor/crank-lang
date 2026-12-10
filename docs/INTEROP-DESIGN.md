# Interop design: C structs, pointers, callbacks, ownership, WASI and components

Status: design only, 2026-12-10. Nothing here is implemented. It extends the
closed scalar/byte-slice C boundary in [C-INTEROP.md](C-INTEROP.md), the
provider descriptors in [NATIVE-PROVIDER-RUNTIME.md](NATIVE-PROVIDER-RUNTIME.md)
and the private `env` contract in [HOST-ABI.md](../HOST-ABI.md), and it is
ROADMAP phase 5 ("Interop: WASI, Component Model").

## Summary

Two layers with different trust models:

1. **C layer (native only, unsafe).** `extern "C" type` records with C layout,
   raw pointers usable only inside lexical `unsafe`, C-callable Crank functions
   for callbacks, ownership transfer tied to a named allocator descriptor, and an
   optional header-ingestion tool. It stays native-only (E212), as today.
2. **Component layer (safe, all four backends).** A WIT mapping of Crank types,
   WASI 0.2 (preview 2) worlds as imported interfaces, and resource handles as affine
   owners reachable only through a capability context. The interpreter and
   native backend implement the same worlds with host shims, so one program has
   one meaning everywhere.

## Where it attaches today

- Parsing: `extern "C" fn ...;` and `extern "C" allocator` in the declaration
  parser of `frontend.py`; `unsafe { }` is parsed as an `unsafe` node (`frontend.py` ~674).
- Checking: `validate_foreign_declaration` (closed scalar set `FOREIGN_SCALARS` plus
  `[]u8`/`mut []u8`, E210); the checker's `unsafe_depth` counter and the E211 check
  in the checker's `call` method (`frontend.py` ~1832); `native_only_feature_token` / `reject_foreign_features` (E212),
  called by `direct_wasm.py` and the Clang Wasm path; `lower_with_native_evidence`
  in `ir.py` caches that walk.
- Native lowering: `backend.py` call lowering captures every foreign operand
  (`plan_call` steps, `StepKind.CAPTURE_VALUE`), expands slices to pointer + length,
  brackets the call with `uni_foreign_active`, and public entries trap while it is
  set; `foreign_header` / `foreign_parameter_types` write `module.imports.h`.
- Linking: `native_build.py` `foreign_object_inputs`, `stage_foreign_objects`,
  `verify_foreign_inputs` (hashed, staged ELF objects and archives).
- Layout: `backend_layouts.py` already has `Struct`, `Array`, symbolic `Pointer`,
  `calculate_layout` and the `WASM32` / `NATIVE64` targets, but documents itself as
  internal storage layout, not a public ABI.
- Wasm imports: `wasm_binary.py` `import_function`, `direct_wasm_io.py`
  `install_io_imports`, `wasm_abi.py` `signature` (hidden context pointer last).
- Effects: `native_callback_effects.py` is a may-effect analysis for provider
  callbacks; foreign calls are "unknown effects" and block the freestanding profile.

## 1. C structs: `extern "C" type`

```uni
extern "C" type Point { x: f64, y: f64 }
extern "C" type Header { tag: u32, flags: u8, _pad: [3]u8, len: u64 }

extern "C" fn point_norm(p: Point) -> f64;
extern "C" fn header_fill(out: mut []Header) -> i32;
```

Rules:

- Fields: foreign scalars, `u8`/`i8`/`u16`/`i16`/`bool` (bool is C `_Bool`, 1 byte;
  a load of a value other than 0/1 from C is a checked trap at the boundary),
  fixed arrays `[N]T` of admitted types, other `extern "C" type`s, and
  `Ptr(T)`/`MutPtr(T)` (section 2). No owners, slices, errors, enums, contexts,
  comptime parameters. Field order is declaration order; layout is the C rule
  for the target (`calculate_layout` on a `Struct` with `NATIVE64`), never reordered.
- An `extern "C" type` is a plain copyable value in safe code: construct,
  read, compare, pass, store in `Buffer`. Only the declaration fixes its layout.
- New admitted foreign parameters: an `extern "C" type` by value, and
  `[]T` / `mut []T` for any admitted `T` (generalizing the `[]u8` rule: pointer +
  `size_t` count of elements, borrowed for the call only). Results may be an
  `extern "C" type` by value.
- Layout verification: `module.imports.h` gets the struct definition plus
  `_Static_assert(sizeof/_Alignof/offsetof)` lines. With `--foreign-header H`
  the build compiles a probe that includes the user's header and the generated
  asserts against the C definition of the same tag name; a mismatch is a build
  error naming the field. Without a header the asserts only pin Crank's own view.

Diagnostics: **E213** invalid C layout (inadmissible field type, recursive
by-value field, empty record, name collision with a reserved C identifier).

## 2. Raw pointers only under lexical unsafe

Types use the existing `identifier "(" type ")"` grammar, so no parser change:
`Ptr(T)` (read-only) and `MutPtr(T)`, with `T` an admitted C type or `Opaque`
(C `void`). Pointers are nullable, copyable, carry no borrow origin and own nothing.

```uni
extern "C" fn ctx_new() -> MutPtr(Opaque);
extern "C" fn ctx_feed(c: MutPtr(Opaque), data: []u8) -> i32;

fn checksum(data: []u8) -> !u32 {
    unsafe {
        let c = ctx_new()
        if ptr_is_null(c) { return fail("ctx_new failed") }
        defer ctx_free(c)
        let header = ptr_read(ptr_cast(c, Header))      // copy out, checked bool
        let view = slice_from_raw(ptr_cast(c, u8), 16)  // borrowed, lexical
        return header.tag + view[0] as u32
    }
}
```

- Every operation that creates or uses a pointer is an intrinsic that requires
  lexical `unsafe`: `ptr_read`, `ptr_write`, `ptr_offset`, `ptr_cast`,
  `ptr_of(slice)`, `slice_from_raw(p, n)`, `mut_slice_from_raw(p, n)`.
  `ptr_is_null` and `null(T)` are safe (they read no memory).
- A pointer-typed local, parameter or field may exist only in a function that
  contains an `unsafe` block or is itself foreign-facing; safe signatures
  (exported or plain) cannot mention `Ptr` (E214). This keeps raw pointers out of
  safe APIs; a wrapper author exposes slices, owners or `extern "C" type` values.
- `slice_from_raw` produces a borrow whose origin is the enclosing `unsafe` block
  (a new origin kind in `origins.py`), so it cannot escape the block, be stored in
  an owner, or outlive it. That is conservative: valid longer lifetimes need a
  copy (`clone`), which is explicit.
- Bounds of a raw-derived slice are the given length; ordinary indexing checks
  still run. Pointer arithmetic is unchecked (unsafe author's contract).

Diagnostics: **E214** raw pointer outside unsafe (operation, or `Ptr` in a safe
signature, an owner field, a context or a `Buffer` element).

## 3. Callbacks: C-callable Crank functions

```uni
extern "C" type Pair { key: u64, val: u32 }
extern "C" fn qsort(base: MutPtr(Opaque), n: u64, size: u64,
                    cmp: CFn(fn(Ptr(Opaque), Ptr(Opaque)) -> i32));

extern "C" fn by_key(a: Ptr(Opaque), b: Ptr(Opaque)) -> i32 {   // has a body
    unsafe {
        let x = ptr_read(ptr_cast(a, Pair)).key
        let y = ptr_read(ptr_cast(b, Pair)).key
        if x < y { return -1 }
        if x > y { return 1 }
        return 0
    }
}

fn sort_pairs(items: mut []Pair) {
    unsafe { qsort(ptr_of(items), items.len as u64, size_of(Pair), c_fn(by_key)) }
}
```

- `extern "C" fn` **with a body** defines a function with the C calling convention
  and a stable C symbol (the declaration name). Parameters and result follow the
  foreign type rules of sections 1-2. It cannot declare `using`, constraints,
  comptime parameters or a `!T` result: a C caller cannot see a Crank error, so the
  body must `catch`. A trap inside a callback aborts the process (same as Rust's
  `extern "C"` panic-abort since 1.81); it never unwinds through C frames.
- `CFn(fn(A..) -> R)` is the function-pointer type; `c_fn(name)` names a
  callback-defining function and is a compile-time constant. There are no
  closures: state travels through a `MutPtr(Opaque)` user-data parameter, which is
  unsafe by construction.
- Reentry: today `uni_foreign_active` is a flag and public entries trap while it
  is set. It becomes a per-thread depth counter. A callback entry **requires**
  depth > 0 on the calling thread (so it is reached only from inside a foreign
  call made by this runtime) and saves/restores it; public entries still trap
  while depth > 0. A callback invoked later from another thread traps.
- Effects: callbacks are roots in `native_callback_effects.py` (unknown caller), and a
  foreign call that receives a `CFn` inherits the callback's effects in
  `function_effects.py`, so allocation evidence stays sound.

Diagnostics: **E215** invalid callback (body with `using`/`!T`/generic parameters,
`c_fn` of a non-callback function, `CFn` signature mismatch).

## 4. Ownership transfer contracts

Ownership crosses only with a named allocator, reusing `extern "C" allocator`
descriptors (`uni_allocator_provider_v1`) so the party that frees uses the same
allocator that allocated. Default stays borrow-for-the-call.

```uni
extern "C" allocator zlib_heap;
extern "C" fn deflate_into(src: []u8, out: take Buffer(u8) in zlib_heap) -> i32;
extern "C" fn read_blob(path: []u8) -> !give Buffer(u8) in zlib_heap;
```

- `take T in A` (Crank -> C): the argument must be an owner allocated by `A`
  (checked through the allocation-domain machinery of
  [ALLOCATION-DOMAINS-DESIGN.md](ALLOCATION-DOMAINS-DESIGN.md)); it is moved, like any
  ownership transfer, and C receives `(T *data, size_t len, size_t cap)`.
- `give T in A` (C -> Crank result): C returns the triple; the guest checks
  `len <= cap`, non-null when `cap > 0` and alignment, then adopts it as an owner
  whose drop releases through `A`. `!give` maps a C status out-parameter to an
  error (null/negative status fails with a fixed message).
- Admitted `T`: `Buffer(E)` where `E` is an admitted C element. Nested owners do
  not cross; a `Text` crosses as `Buffer(u8)` plus UTF-8 validation on `give`.
- The prototypes in `module.imports.h` carry the contract as comments and as
  a struct `uni_owned_<elem>` triple, so C authors see who frees.

Diagnostics: **E216** ownership contract violation (allocator mismatch, borrowed
or nested owner passed to `take`, `give` of a non-admitted type).

## 5. Header ingestion (optional tool)

`python3 uni.py bindgen header.h --match 'png_*' -o png.uni` runs
`clang -Xclang -ast-dump=json -fsyntax-only` and writes reviewable Crank source:
`extern "C" type`s, `extern "C" fn` declarations, `Opaque` for incomplete types,
and a comment per skipped declaration with the reason (variadic, bitfield,
union, `long double`, macro constant). It never runs implicitly during a build;
the generated file is checked in (explicit, like Zig's `translate-c` output
reviewed by hand and unlike `@cImport`). The `--foreign-header` probe of
section 1 keeps generated layouts honest when the header changes.

## 6. WASI 0.2 (preview 2) and the Component Model

Standard: the Component Model canonical ABI and WIT, WASI 0.2.x worlds. The
first world is `wasi:cli/command` (stdin, stdout, stderr, exit, environment),
then `wasi:filesystem` and `wasi:clocks`. WASI 0.3 async waits for phase 4.
E210-E219 is the interop range in the diagnostic registry of
docs/DESIGN-ORDER.md (branch `docs/design-order`).

Type mapping (WIT <-> Crank):

| WIT | Crank |
| --- | --- |
| `bool`, `u8..u64`, `s32`, `s64`, `f32`, `f64` | same scalars (`s*` = `i*`) |
| `string` | `Text` (owned) / `[]u8` validated UTF-8 borrow on params |
| `list<T>` | `Buffer(T)` result, `[]T` param |
| `record` | `type` (field names kebab-case <-> snake_case) |
| `variant` / `enum` / `option<T>` | `enum` with payloads / without / a generated two-variant generic enum (Crank has no `Option` today) |
| `result<T, E>` | `!T` when E is `string` or an error enum mapped to its message; otherwise an explicit `Result(T, E)` enum |
| `own<R>` | affine owner of a resource type, dropped by `[resource-drop]` |
| `borrow<R>` | borrowed parameter of that owner (existing loan rules) |

Resources and capabilities. WIT-ingested interfaces become Crank modules with a
`context`. A resource handle can only be produced by a function that requires
that context, so authority is visible in signatures:

```uni
import "wasi:filesystem/types@0.2.3" as fs      // generated by uni.py wit-bindgen

fn count_lines(dir: fs.Descriptor, name: Text) -> !u64 using fs.Fs {
    let file = try fs.open_at(dir, name, fs.READ)   // own<descriptor>, dropped at scope end
    let bytes = try fs.read_all(file)
    return count(bytes, '
' as u8)
}
```

`IO` (today an empty marker, ROADMAP phase 2) becomes the private-field
context of STDLIB-DESIGN.md section 3 (`with IO = stdio(host)`); its streams
are the `wasi:cli` stdin and stdout resources. `Host` tokens and WIT
resources are one mechanism. Core modules keep the `wasi_snapshot_preview1`
lowering of STDLIB-DESIGN.md slice 4 until slice 8 here adds the WASI 0.2
component build; library and user code do not change at that point.
Resource owners obey ownership exactly like `Buffer`: no copy, move on
transfer, drop calls the destructor import. Handles are i32 indices into the
host table; they are not forgeable from safe code because no conversion from an
integer exists.

Diagnostics: **E217** WIT construct with no mapping (e.g. `flags` until
implemented, `future`/`stream` before phase 4), reported by the ingestion tool and
by the checker when a hand-written interface uses it.

## Lowering per backend

| Feature | Interpreter | Native C | Clang Wasm | Direct Wasm |
| --- | --- | --- | --- | --- |
| C structs, pointers, callbacks, `take`/`give` | E212 | C struct + asserts; pointer = C pointer; callback = C function with depth check | E212 | E212 |
| Header ingestion | tool output only | probe compile | n/a | n/a |
| WIT records/variants/lists | Python values | existing layouts | canonical ABI lift/lower in emitted C | canonical ABI lift/lower in `wasm_code` |
| WASI p2 imports | Python host implementing the world (`runtime.py`) | C shim to POSIX in `c_runtime.h` | `import_module("wasi:cli/stdout@0.2.x")` attributes | `import_function("wasi:...")` |
| Component packaging | n/a | n/a | `wasm-tools component new` on the core module plus WIT custom section | same |
| `cabi_realloc` export | n/a | n/a | wraps the module allocator | wraps `wasm_allocator.py` |

The canonical ABI copy is the only cost on Wasm: strings and lists are copied
into guest memory by the host (as today's `read` import), owned resources are
i32. The env contract of HOST-ABI.md remains the default; `--wasm-host wasi-p2`
selects the component build. Programs that do not import WIT interfaces emit
exactly today's module (no `cabi_realloc`, no extra imports).

## Interaction with the rest of the language

- **Ownership/borrowing:** borrow-for-the-call stays the default and the only
  safe-code path; `take`/`give` reuse moves and allocation domains; raw-derived
  slices get a lexical origin; WIT `own`/`borrow` map one-to-one onto owners and loans.
- **Comptime generics:** foreign declarations stay monomorphic. A generic Crank
  wrapper may call several foreign functions; `extern "C" type` may be a type
  argument of ordinary generics (it is a plain value). A new comptime intrinsic
  `size_of(T)` (C `sizeof` for admitted types) is needed by callbacks.
- **Errors:** errors never cross C (callbacks cannot return `!T`; `!give` maps a
  status). On components `!T` is `result<T, string>`.
- **Capabilities:** C calls stay unknown-effect and context-free. Component
  imports are reachable only through `using` contexts, so the WASI authority of a
  function is in its signature.

## Comparison

- **Rust:** `#[repr(C)]`, `*const/*mut` with unsafe deref, `extern "C" fn` items as
  callbacks, panic-abort at the boundary since 1.81, bindgen as a build script.
  We match all but make bindgen output checked-in and forbid pointers in safe
  signatures (Rust allows them). Rust's `wit-bindgen` is the model for section 6.
- **Zig:** `extern struct`, `[*c]T`, `callconv(.C)`, `@cImport` at build time. Zig
  has no unsafe marker; we keep one. We reject implicit `@cImport`.
- **Go:** cgo copies rules, runtime pointer checks, expensive calls (~tens of ns)
  because of stack switching. Crank calls are direct C calls with two stores.
- **Swift:** imports C headers through Clang modules and maps ownership with
  annotations (`CF_RETURNS_RETAINED`); `give`/`take` are the explicit analogue.
- **C++:** layout-compatible by definition; no safety boundary to compare.

## Principles check

1. **Safety by default.** Safe code cannot reach UB: every pointer operation,
   foreign call and callback body pointer use needs lexical `unsafe` (E211/E214);
   `Ptr` cannot appear in safe signatures; `give` validates triples; bool loads are
   checked; component handles are unforgeable. Conservatism stated: raw-derived
   slices die at the `unsafe` block; callbacks only during a foreign call; no closures.
2. **Proven checks cost nothing.** No check is removed. Added checks (bool
   validation, `give` triple, callback depth) are boundary-only. If the depth
   check is later elided for callbacks whose only caller is proven synchronous,
   the proof goes to SPEC.md first.
3. **One meaning, every backend.** The C layer is a recorded departure: native
   only, rejected with E212 on the other three before output, as today (C has no
   portable meaning on Wasm hosts). The component layer has one meaning: the same
   WIT world is implemented by the interpreter host, the native shim and real
   imports on both Wasm backends, and differential tests compare bytes and exit
   status on all four.
4. **Performance.** Foreign call overhead is the operand captures plus two
   stores of the active counter; structs pass by value per the C ABI; slices
   pass with no copy. Target: qsort benchmark within 1% of the C program by
   executed instructions; WASI p2 word-count within the canonical-ABI copy of
   the env build. Any gap is named in the benchmark doc.
5. **Explicit over implicit.** `unsafe` marks trust; `take`/`give ... in A` names
   transfer and the freeing allocator; `using fs.Fs` names authority; bindings are
   checked-in source, never generated during a build.
6. **Zero cost when unused.** No new runtime state unless a foreign function,
   callback or WIT import exists (the counter is emitted only with foreign
   functions, as `uni_foreign_active` is today); the existing benchmark set must show
   identical instruction counts via `bench_changed.py`.
7. **Standards.** C11 layout and `_Static_assert` on the target ABI (SysV x86-64,
   AAPCS64); Clang's JSON AST for ingestion; WIT, the canonical ABI and WASI 0.2;
   `wasm-tools` for packaging. Departure: `result<T, E>` with non-string E maps to an
   explicit `Result` enum rather than `!T`, recorded here.
8. **Measure, record.** Each slice below lands with its benchmark under the count
   gate and its numbers in `docs/INTEROP-BENCHMARK.md`, including negative results.

## Benchmark that gates it

- `benchmarks/interop-sort` (native): 1M `Pair` records sorted with libc `qsort`
  and a Crank `by_key` callback, plus a 10M-call loop of `point_norm(Point)`. C
  baseline: the same program in C. Gate: executed instructions (perf_event_open)
  <= C + 1%, and the existing suite unchanged.
- `benchmarks/wasi-word-count` (both Wasm backends under Wasmtime, interpreter and
  native via shims): word-count over stdin through `wasi:cli`. Gate: guest
  instructions (`wasm_instruction_profile.py`) <= env-contract build + copy bytes,
  counted by the existing copy-byte-weighted gate.

## Test plan

- Checker: one rejection test per new diagnostic E213-E217 and per rule bullet
  (pointer in safe signature, `slice_from_raw` escape, callback with `!T`,
  allocator mismatch on `take`), mirroring the existing C-INTEROP tests.
- Layout: `backend_layouts` unit tests against `offsetof` from a compiled probe
  on native64; a deliberately mismatched header must fail the build.
- Native runtime: callback reentry (allowed inside a call, trap outside, trap on
  public reentry), `give` with corrupted triples traps, `take`/`give` leak checks
  under the ownership sanitizer and ASan.
- E212: every C-layer form rejected on interpreter, Clang Wasm and Direct Wasm,
  including unused declarations.
- Components: differential tests (`wasm-differential.mjs`, `conformance.py`) for
  each mapped WIT type round-trip on all four backends; Wasmtime run via
  `scripts/check_wasmtime.py` with a `wasi-p2` group; `wasm-tools validate` on the
  component; resource drop order and double-drop rejection.
- Fuzz: extend `fuzz_differential.py` with generated records crossing WIT.

## Implementation plan (PR-sized slices)

| # | Slice | Size |
| --- | --- | --- |
| 1 | `extern "C" type` parse/check (E213), layout via `calculate_layout`, header emission with static asserts, by-value params/results | M (~500 lines + tests) |
| 2 | `[]T`/`mut []T` foreign slices for admitted `T`; `--foreign-header` probe | S (~250) |
| 3 | `Ptr`/`MutPtr`/`Opaque`, unsafe intrinsics, lexical origin for `slice_from_raw` (E214) | M (~600) |
| 4 | Callbacks: `extern "C" fn` with body, `CFn`, `c_fn`, depth counter, effects (E215); `interop-sort` benchmark | M (~600) |
| 5 | `take`/`give ... in A` over provider descriptors (E216) | M (~450) |
| 6 | `uni.py bindgen` tool and its golden tests | S (~350) |
| 7 | WIT type mapping and canonical ABI lift/lower for scalars, strings, lists, records (Clang + Direct Wasm), `cabi_realloc` | L (~900) |
| 8 | `wasi:cli/command` world: interpreter and native shims, `--wasm-host wasi-p2`, component packaging, `wasi-word-count` benchmark | L (~800) |
| 9 | Resources: `own`/`borrow` as owners/loans, capability contexts, `wit-bindgen` ingestion (E217), `wasi:filesystem` subset | L (~900) |

Slices 1-6 depend only on the current native interop; 7-9 need phase 2's real
`IO` capability (ROADMAP entry criterion) and leave async to phase 4.

## Decided (2026-12-10)

From [DESIGN-ORDER.md](DESIGN-ORDER.md) section 5:

- D5-1: `bool` fields are admitted with the checked load (`_Bool` is the C ABI
  type); authors who want no check write `u8`.
- D5-2: native WASI is a shim, and it is the D3 host adapter, not a second one;
  Wasmtime in CI is the conformance reference.
- D5-3: unions and bitfields are excluded; ingestion reports them as skipped.
