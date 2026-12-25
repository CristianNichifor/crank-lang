# Unsafe memory model (design)

Status: partly built.

- Built: `unsafe` blocks, `Ptr` and `MutPtr`, `base:ptr` with `ptr.read_volatile` and
  `ptr.write_volatile`, `base:c`, the interpreter traps R030 to R035, E374 for `core:`, W370, and
  the site checks W378 and W379 with `--strict-unsafe` (#277): SPEC.md "base:c types, pointers and
  callbacks".
- Not built: `base:mmio` (S6) and `--check-unsafe` on compiled backends (S4).

Written 2026-12-10 from `origin/dev` at 3db5a65. SPEC.md states current behaviour.

Status note (2026-12-24): parts are now implemented, among them `unsafe` blocks, `base:ptr` (with
`ptr.read_volatile` and `ptr.write_volatile`), `base:c` pointers and the interpreter's raw access
traps R030-R035. `base:mmio` and `--check-unsafe` as described here do not exist. SPEC.md states
current behaviour.

This document fixes what `unsafe` means for memory: which operations it
unlocks, what the author must guarantee, what the compiler keeps assuming, and
how the four backends lower and check it. It is the model under D5
(`docs/design/interop-design.md` on `docs/design-interop`), which introduces
`Ptr(T)`, `MutPtr(T)`, `Opaque` and callbacks but leaves provenance,
aliasing, alignment and initialisation to "the unsafe author's contract".

Claims about current behaviour cite `file:line` at 3db5a65. Claims about
other languages cite a URL; "fetched" means the page was read on 2026-12-10,
"unverified" means the claim is from memory and was not checked.

## 1. Decisions in one page

| # | Rule |
| --- | --- |
| U1 | `unsafe { }` unlocks a closed list of operations and disables no check. Ownership, origin, liveness, `defer`, cleanup, bounds, overflow and `try` rules are unchanged inside it. |
| U2 | Raw pointers are `Ptr(T)` and `MutPtr(T)` (D5): nullable, copyable, no borrow origin, own nothing. `T` is plain data or `Opaque`. |
| U3 | Pointer operations are qualified functions of `base:ptr`; volatile access is `base:mmio`. No operators, no `value.method()`, no address-of for locals. |
| U4 | Provenance is per allocation. A pointer may access only the allocation it was derived from; `ptr.offset` must stay inside it or one past its end. |
| U5 | No type-based aliasing. Memory is untyped bytes; a typed read or write is a byte copy of `size_of(T)`. |
| U6 | Exclusivity extends to raw accesses: storage lent `mut` is touched by nothing else, storage lent read-only is written by nothing. |
| U7 | `ptr.read`/`ptr.write` require `align_of(T)`; `ptr.read_unaligned`/`ptr.write_unaligned` do not. Casting never checks. |
| U8 | There is no undefined value. Reading bytes that were never written is forbidden; every typed value read through a pointer is validated (`bool` is 0 or 1). |
| U9 | Compiler-managed metadata (buffer and slice headers, arena headers, enum tags, locals) is in no pointer's provenance. |
| U10 | Volatile access exists only as `mmio.Region` operations: one access of the stated width per call, never merged, elided or reordered. |
| U11 | `base:ptr` over guest memory runs on all four backends. Only `extern "C"` stays native-only (E212). |
| U12 | The interpreter is the reference checker for unsafe code: it traps on every violation of U4-U9 it can observe. Compiled backends check only under `--check-unsafe`. |
| U13 | `core:` contains no `unsafe`. `base:` and `vendor:` may; an application module may, and is reported by tooling (D6 E805). |

## 2. Goals

- **Performance.** Raw access lowers to one load or store. The model must not
  cost safe code anything: the aliasing facts backends already use
  (section 3.2) stay valid because unsafe authors are bound by U6 and U9, not
  because the compiler turns conservative.
- **Safety.** `unsafe` is a narrow, greppable trust marker. Everything not
  on the U1 list keeps its check. Violations are detectable: the interpreter
  traps on them, and sanitised native builds catch the memory subset.
- **Zero cost when unused.** A program that imports neither `base:ptr` nor
  `base:mmio` and declares no `extern` produces byte-identical C and Wasm
  and unchanged instruction counts.
- **Explicit allocators and capabilities.** Raw memory never implies an
  allocator. Device memory is reached through an `mmio.Region` value that
  is passed explicitly.
- **One failure rule.** No pointer operation is fallible, so none is a `try`
  site. A violated precondition is a trap where it is checked and undefined
  where it is not; it is never a deferred or sticky error.
- **Qualified calls, clear names.** `ptr.read(p)`, not `p.*` or `*p`.
  Names state the precondition they drop (`read_unaligned`).

Non-goals: inline assembly, unions and bitfields (D5-3 excludes them),
atomics (deferred by `docs/design/concurrency-design.md` section 10), pointer
arithmetic operators, user-visible `restrict`/`noalias` annotations.

## 3. What exists today

### 3.1 The unsafe scope

- Grammar: `"unsafe" block` (`SPEC.md:43`); parsed as a statement node
  holding a body (`crank_lang/frontend/frontend.py:675-677`).
- The checker only counts depth (`crank_lang/frontend/frontend.py:1434-1437`). Two operations
  consult it: `native_allocator` (E210, `crank_lang/frontend/frontend.py:1657`) and a call to
  an `extern "C"` function (E211, `crank_lang/frontend/frontend.py:1845-1846`). The IR
  verifier repeats both (`crank_lang/ir/ir_verify.py:211-218`).
- Every analysis walks the body as an ordinary block: ownership
  (`crank_lang/semantics/ownership.py:160`), origins (`crank_lang/semantics/origins.py:406`), liveness
  (`crank_lang/semantics/liveness.py:157`), arena provenance (`crank_lang/semantics/arena_provenance.py:978`). The
  C backend emits the body with no marker (`crank_lang/backends/c/backend.py:1266-1267`).
  `SPEC.md:732-736` states it: "an unconditional local scope with ordinary
  ownership, origin, liveness, defer and cleanup checks".
- `unsafe` and `extern` are native-only: other targets fail with E212
  (`crank_lang/frontend/frontend.py:2085`, `crank_lang/backends/c/backend.py:1599`), and the interpreter rejects
  them at construction (`crank_lang/interpreter/runtime.py:200-202`).
- There are no raw pointer types. C imports take scalars and byte slices
  only; a slice expands to pointer plus length, and C "must not retain or
  use the pointer after returning" (`SPEC.md:719-730`). "Pointer/callback
  transport ... remain future work" (`SPEC.md:755-756`).

### 3.2 What the backends assume about aliasing

- **Mutable parameter exclusivity** (`SPEC.md:109-118`): during a call the
  storage of a `mut` argument is reachable only through that parameter;
  there are no mutable globals. Emitted C marks scalar `mut` parameters
  `restrict` (`crank_lang/backends/c/backend.py:204-209`; aggregates are excluded because it
  cost binary-trees 1.8% instructions, same comment). Direct Wasm keeps a
  scalar `mut` parameter in a local and writes it back only around lending
  calls and returns (`SPEC.md:114-118`).
- **Bound reuse**: after `buffer[index].field = scalar` the next statement
  may reuse the proven bound, because the store "holds neither the buffer
  header nor a plain local index" (`crank_lang/backends/c/backend.py:1119-1123`). Cast range
  checks proven by source bounds are omitted (`crank_lang/backends/shared/backend_ops.py:148`).
- **Strict aliasing is on.** The clang command line has no
  `-fno-strict-aliasing` (`crank_lang/backends/c/backend.py:1740`; release raises `-O2` to
  `-O3` at `crank_lang/backends/c/backend.py:1757`), so emitted C is compiled under C's
  effective-type rule and must never type-pun through an lvalue.
- **Arena safety is static**: "Runtime tags route live blocks but do not
  detect all stale pointers after address reuse. Static provenance
  establishes safety" (`SPEC.md:826-827`).
- **Layouts** are modelled per target and asserted in emitted C, including
  8-byte native pointers (`SPEC.md:559-563`, `crank_lang/backends/c/backend.py:162-166`).
- **Unaligned reads** already exist for bytes: `load_little_endian` reads "at any
  alignment" and traps unless in bounds (`SPEC.md:125-126`).
- **Uninitialised storage is unreachable**: indexing spare buffer capacity
  traps (`SPEC.md:210`, `tests/trap/owning-buffer-uninitialized-index.crk`
  listed at `tools/checks/conformance.py:68`).
- **Sanitiser coverage**: conformance builds the module and its foreign
  object with `-fsanitize=address,undefined` and fails on live allocations
  (`tools/checks/conformance.py:166-172`).
- **Volatile, MMIO, alignment intrinsics**: none. `rg -i "volatile"` over
  `*.py *.h SPEC.md` has no hit. The freestanding profile is Wasm only
  (`docs/reference/freestanding.md:1`).

Every assumption above is discharged today by the checker alone. Raw pointers
are the first feature that can break them from inside the language, which is
why sections 5 and 6 turn each one into an explicit author obligation.

## 4. The unsafe scope (U1, U13)

`unsafe { }` keeps its current meaning. Inside it, and only inside it, a
function may:

1. call an `extern "C"` function (today, E211);
2. construct `native_allocator` (today, E210);
3. call a `base:ptr` operation marked *unsafe* in section 5.2;
4. construct an `mmio.Region` (section 8);
5. use D5's `take`/`give` and `c_fn` forms, as D5 defines.

`unsafe` may **not**:

- move out of a borrowed place, use a moved value, skip a `defer` or leak an
  owner: affine and cleanup checks run unchanged;
- let a view outlive its origin: a raw-derived slice has the enclosing
  `unsafe` block as origin (D5 section 2) and escaping it is **E371**;
- index out of bounds, overflow an integer or ignore a failure: bounds and
  overflow traps and the `try` rule are unchanged, also on raw-derived
  slices;
- alias a `mut` argument (E112) or mutate under a live view (E172);
- fabricate an owner, a slice header, an allocator, a capability or an enum
  from bytes. Owners cross only through D5 `give`; capabilities only
  through their constructors (D3 E141);
- cast a pointer to or from a function (**E377**); callbacks use D5 `CFn`.

A wrapper function hides its `unsafe` block; calling it authorises nothing
in the caller (`SPEC.md:734-735`). There is no `unsafe fn`: a function whose
callers must uphold a precondition takes a `Ptr` parameter, and D5 E214
already confines `Ptr` in signatures to non-exported, unsafe-containing
functions. An `unsafe` block that contains none of the five operations is
**W370** (unused unsafe), so the marker never overstates.

Collections (owner decision 2026-12-10): `base:` and `vendor:` may contain
`unsafe`; `core:` may not (**E374**), which keeps the standard library and
the self-hosted compiler (docs/design/design-order.md principle 7, "uses no `unsafe`") inside
the checked language. Application modules may, and D6 reports it per
dependency (E805).

## 5. Raw pointers (U2-U5, U7-U9)

### 5.1 Types

`Ptr(T)` permits reads, `MutPtr(T)` reads and writes. `T` is `Opaque` or
*plain data*: integers, floats, `bool`, fixed arrays of plain data,
`extern "C" type` records (D5) and `Ptr`/`MutPtr` themselves. Owners,
slices, `str`, error unions, enums, contexts, capabilities and ordinary
records are not admitted (**E370**): their layout is not a public ABI
(`SPEC.md:562-563`) and their validity cannot be checked on read.

A pointer is one machine word: 8 bytes native, 4 bytes wasm32, matching the
asserted layouts (`crank_lang/backends/c/backend.py:162`). `MutPtr(T)` converts to `Ptr(T)`
implicitly at a call; nothing converts back.

`ptr.size_of` and `ptr.align_of` of a pointer, or of a fixed array of
pointers, count target words: emitted C uses `sizeof(void *)` (8 native,
4 on Clang Wasm), Direct Wasm uses 4 and the interpreter, which models
native64, uses 8. *Implemented (feat/unsafe-u4).* Pointer storage itself
(locals, fields, parameters) is still one 64-bit `usize` word on every
target, with wasm32 addresses zero-extended into it; narrowing it to
`i32` on the two Wasm backends is open work, so the 4-byte word above is
the layout the size operations report, not yet the storage width.

Pointers are values with no origin, so the checker cannot reason about them.
D5 E214 therefore keeps them out of safe signatures, owner fields, contexts
and buffer elements. This design adds: a pointer is not in the spawn type
table of `docs/design/concurrency-design.md` section 2.4, so it cannot cross a
`spawn` (that document's code applies).

### 5.2 Operations: `import "base:ptr"`

D5 spells these `ptr_read`, `slice_from_raw` and so on as bare intrinsics.
Under the qualified-call decision they are functions of `base:ptr`; the
semantics are D5's unless stated.

| Function | Needs `unsafe` | Meaning |
| --- | --- | --- |
| `ptr.null(T) -> MutPtr(T)` | no | the null pointer |
| `ptr.is_null(p) -> bool` | no | address is zero |
| `ptr.address(p) -> usize` | no | the address; does not expose provenance for later use |
| `ptr.equal(a, b) -> bool` | no | addresses are equal |
| `ptr.size_of(T)`, `ptr.align_of(T) -> usize` | no | target layout of plain data; compile-time constants |
| `ptr.of(ref place) -> Ptr(T)` | yes | a scalar place of type `T`, or the first element of an array or slice place of `T`; provenance is that place's bytes |
| `ptr.of_mut(mut place) -> MutPtr(T)` | yes | same, writable; the place must be mutable (E110) |
| `ptr.read(p: Ptr(T)) -> T` | yes | aligned typed read, validated |
| `ptr.write(p: MutPtr(T), v: T)` | yes | aligned typed write |
| `ptr.read_unaligned`, `ptr.write_unaligned` | yes | same without the alignment precondition |
| `ptr.offset(p, n: isize) -> same` | yes | `n` elements of `T`; in bounds or one past (U4) |
| `ptr.cast(p, U) -> Ptr(U)` or `MutPtr(U)` | yes | reinterpret pointee; keeps mutability and provenance |
| `ptr.copy(dst: MutPtr(T), src: Ptr(T), n: usize)` | yes | `n` elements, ranges may overlap |
| `ptr.slice_from_raw(p, n) -> []T` | yes | borrowed view, origin = enclosing `unsafe` block |
| `ptr.mut_slice_from_raw(p, n) -> mut []T` | yes | same, exclusive |

`ptr.of` takes a borrowed place written `ref place` (`mut place` for
`ptr.of_mut`): a local, parameter, field or element of plain data, or an
array or slice whose elements the pointer then addresses. Anything else is
E103 (not a borrow), E122 (not a stable place) or E370 (not plain data).
This replaces the earlier slice-only rule so pointers can address real
storage, at a cost on the compiled backends: a scalar local lives in a C
automatic or a Wasm local, and the Direct Wasm caching of `mut` scalars
(`SPEC.md:114-116`) depends on that. A local whose address is taken must
move to memory (a C automatic whose address escapes; a shadow-stack slot
on Wasm) and lose that caching. Emitted C (native and Clang Wasm) takes
the address of the C automatic, and clang keeps it in memory; Direct Wasm
has no shadow stack yet and rejects `ptr.of` and `ptr.of_mut` with E130.
*Implemented on the interpreter, native and Clang Wasm (feat/unsafe-u4).*

`ptr.write(p, v)` evaluates `v`, then `p`, then checks the access, so the
value's effects happen even when the access traps. The lowering is
`assert((v or true) and 1 / address(p) == 0)`: `and` sequences its
operands on every backend. Strict left-to-right (`p` before `v`) needs a
temporary the checker lowering cannot introduce yet; the interpreter follows
the same order as the compiled backends so differential runs agree.

There is no `ptr.from_address` in hosted profiles. An integer becomes a
pointer only through `mmio.region` (section 8). This is the "strict
provenance" position: `ptr.address` is one-way.

### 5.3 Provenance (U4, U9)

Each pointer carries, abstractly, the *allocation* it may access. Allocations
and how a pointer acquires them:

| Source | Allocation | Ends |
| --- | --- | --- |
| `ptr.of(ref x)`, `ptr.of_mut(mut x)` | exactly the bytes of `x`, or of its elements `x[0..len]` for an array or slice | when the scope that owns `x` ends, or the backing of a slice is freed, reset or grown |
| result of an `extern "C"` call | whatever the C contract says | per the C contract |
| `ptr.offset`, `ptr.cast`, copies | inherited | inherited |
| `ptr.null` | none | never valid for access |

Rules the author must uphold:

- **P1 Bounds.** Every access of `size_of(T)` bytes lies inside the
  allocation. `ptr.offset` results lie inside it or one past the end; so the
  native lowering can be C pointer arithmetic.
- **P2 Liveness.** No access after the allocation ends. Buffer growth,
  `arena_reset` and owner drop end it; static provenance, not runtime tags,
  is what makes arenas safe today (`SPEC.md:826-827`), and pointers are
  outside that proof.
- **P3 Metadata.** Buffer headers, slice descriptors, arena and allocator
  headers, enum tags, error slots and locals belong to no allocation a
  pointer can have. `ptr.of` covers elements only. This is what keeps the
  bound-reuse proof (`crank_lang/backends/c/backend.py:1119-1123`) valid across a raw store.
- **P4 Zero size.** An access of zero bytes (`n == 0` in `copy` or
  `slice_from_raw`) is valid for any pointer, including null, matching the
  existing C-import rule that an empty slice may be null (`SPEC.md:725`).

### 5.4 Aliasing (U5, U6)

**No type-based aliasing.** A `Ptr(u32)` and a `Ptr(f32)` may address the
same bytes; reading one after writing the other yields the reinterpreted
bytes. This is free because typed access lowers to a fixed-size
`__builtin_memcpy`, which clang folds to a single load or store at `-O1`
and above (estimate from compiler behaviour, not measured here; slice S2
measures it). It also keeps emitted C correct under the strict-aliasing
default (`crank_lang/backends/c/backend.py:1740`) without a flag change that would touch safe code.

**Exclusivity extends to raw accesses.** The compiler assumes nothing about
two raw pointers relative to each other. It assumes the following about raw
accesses relative to *checked* storage, and the author must make it true:

- **A1.** While storage is lent `mut` (a `mut` argument for the call, a
  `mut` slice for its scope, a `mut_slice_from_raw` view), it is read and
  written only through that loan. This is what `restrict` on scalar `mut`
  parameters (`crank_lang/backends/c/backend.py:208`) and Direct Wasm local caching assume.
- **A2.** While storage is lent read-only (a `[]T` view, a `ref`
  parameter, a `slice_from_raw` view), nothing writes it.
- **A3.** A pointer from `ptr.of_mut(s)` is the loan `s` for A1: using both
  `s` and the pointer inside the block is allowed, as they are the same
  loan. A pointer from `ptr.of(s)` is never written through, even after a
  cast (there is no `Ptr` to `MutPtr` conversion).
- **A4.** A pointer handed to C is governed by the C function's contract;
  the default remains "not retained after return" (`SPEC.md:725-726`). C
  that retains it must be wrapped so the backing outlives the retention.

A1-A3 are checked statically where a slice is involved, because
`ptr.of_mut(s)` takes the exclusive loan of `s`'s root for the rest of the
`unsafe` block (the existing E112/E172 machinery sees it as a `mut` use).
What stays unchecked at compile time is two pointers to the same foreign
allocation, which the compiler makes no assumption about anyway.

No `restrict` is emitted on anything pointer-typed, and no user-facing
`noalias` annotation exists. ROADMAP next action 2 (`ROADMAP.md:47-48`,
"emit `restrict` or copy to locals where exclusivity is proven") stays sound
under A1.

### 5.5 Alignment (U7)

`ptr.read` and `ptr.write` require the address to be a multiple of
`ptr.align_of(T)` for the target layout (native64 or wasm32,
`SPEC.md:559-560`). `ptr.cast` and `ptr.offset` never require alignment;
only access does. `slice_from_raw` requires it, since a slice is indexed
with aligned loads. The `_unaligned` pair drops the precondition and costs
the same on x86-64, AArch64 and Wasm (estimate; Wasm load alignment is a
hint and never traps, unverified:
https://webassembly.github.io/spec/core/syntax/instructions.html).

### 5.6 Initialisation and validity (U8)

Crank has no `undefined`. Safe code cannot observe an unwritten byte
(`SPEC.md:210`), and unsafe code must not either:

- **I1.** A read of bytes never written since allocation is forbidden. Fresh
  foreign memory (`malloc`) must be written, by Crank or by C, before it is
  read or viewed with `slice_from_raw`. `mut_slice_from_raw` over unwritten
  memory is allowed for writing only; element reads through it fall under I1.
- **I2.** A typed read yields a valid value or traps: `bool` must be 0 or 1
  (D5-1 decided the checked load); integers, floats and pointers accept every
  bit pattern; padding bytes of an `extern "C" type` are not read as data.
  Because enums and owners are not pointees (E370) there is no other invalid
  value to produce.
- **I3.** Guest allocations handed out through `ptr.of_mut` are already
  initialised, since a slice covers only committed elements.

## 6. Safe wrappers

A wrapper is a module that exports safe functions over `unsafe` bodies. It
is sound when every exported function, for every argument a safe caller can
construct, upholds P1-P4, A1-A4, U7 and I1-I2. The language helps as follows.

1. **Module privacy is the trust boundary.** File = module, private by
   default, explicit `export`. A record that holds a pointer cannot be
   exported with that field reachable (E214 covers `Ptr` in exported
   signatures and owner fields); the wrapper exports an opaque handle type and
   functions over it. An invariant such as "`len <= cap` and `data` points
   to `cap` bytes" is established in the constructor and relied on by the
   other functions of that module only.
2. **Lifetimes use existing forms.** A handle is an owner; its release is the
   module's `destroy` function, called by the caller or by `defer`. A view
   into foreign memory leaves the wrapper only as a copy, or as a slice whose
   origin is a parameter (the inferred-origin rule, `SPEC.md:345-352`), never
   as a raw-derived slice (E371).
3. **Allocation is explicit.** A wrapper that allocates takes an
   `Allocator` argument or a D5 `give ... in A` contract. Raw memory never
   carries an implicit allocator.
4. **Failure is local.** A fallible wrapper returns `E!T` and its caller
   writes `try` on that line. A C status code is converted inside the
   `unsafe` block; nothing is recorded for later.
5. **Effects stay honest.** A foreign call carries unknown allocation and
   side effects through wrappers and blocks allocation-free and freestanding
   proofs (`SPEC.md:735-737`). `base:ptr` operations over guest memory carry
   no such effect: they allocate nothing and call nothing.

Each `vendor:` wrapper ships a "Safety" comment per `unsafe` block naming
which of P1-P4, A1-A4, U7, I1-I2 it relies on and why they hold; tooling
(D6) lists blocks without one.

## 7. Checking (U11, U12)

Checked semantics and differential parity apply to *defined* programs: one
that upholds every rule behaves identically on the four backends. A program
that breaks a rule has no parity guarantee on compiled backends, and the
interpreter must reject it.

**Interpreter (reference).** Guest memory reachable by pointers is modelled
as allocations with an id, a byte array, an initialised-bit map and a live
flag. A pointer is `(allocation id, offset, mutable)`; null is its own
value. Each operation checks, and raises a runtime fault on failure:

| Trap | Condition |
| --- | --- |
| R030 | access through null or a pointer with no allocation |
| R031 | access or `offset` outside the allocation (P1, P3) |
| R032 | access after the allocation ended (P2) |
| R033 | misaligned `read`/`write`/`slice_from_raw` (U7), using the target layout selected for the run |
| R034 | read of an unwritten byte (I1) or invalid `bool` (I2) |
| R035 | raw access that conflicts with a live checked loan (A1, A2) |

R035 reuses the dynamic lend check that `docs/design/concurrency-design.md`
section 5.4 specifies as a test oracle. Trap codes in the tree are R001-R006,
R010 and R099 (`crank_lang/interpreter/runtime.py:225-579`); R030-R035 are proposed here and take
the R030-R039 block in the registry (`docs/design/design-order.md` section 3).
R020-R029 stays unassigned because the superseded concurrency design used
it for its deadlock trap.

*Implemented (feat/unsafe-u4).* The interpreter gives each place passed to
`ptr.of` or `ptr.of_mut` one allocation: a base address (from 0x10000,
16-byte aligned, with a gap so one past the end never lands in the next
allocation), the element size and one place per element. The same place
yields the same address while it lives. `read` and `write` trap R030 at
null or an address outside every allocation, R031 at one past the end or
between elements, and R032 once the owning local's scope has ended;
`offset` traps pointer_out_of_bounds when it leaves `[base, end]` and R032 on an ended
allocation. A by-reference parameter aliases its caller's storage, so
taking its address never ends with the callee. A by-value scalar parameter
owns a separate copy that expires when the function returns. Not yet modelled:
byte-level reinterpretation (`ptr.cast`) and allocations behind slices of
arena or buffer backing that is later reset. Emitted C checks only null
before each access and `offset` of null by a nonzero count, then copies
bytes through the address (section 10); bounds and liveness on native come
from the sanitiser build.

*Implemented (feat/unsafe-u5).* The interpreter traps R033 when an address
is off the element alignment the checker records for `ptr.of`, R034 when a
place holds no value, and R035 when a pointer taken before a call accesses
storage the call holds as a `mut` parameter, or writes storage it holds as
a `ref` parameter; a pointer re-derived through the parameter is that loan
(A3). The interpreter tracks the loan generation and read/write origin on
each derived pointer. Loans begin at call entry even when the callee
creates the first raw pointer in the program. A fresh pointer can compare equal to an older one
without giving the older pointer access. Copying, `ptr.offset` and
value-preserving integer casts retain that origin. General integer arithmetic
does not confer loan rights. Compiled address words are unchanged.
The interpreter also traps R035 for any raw access to the backing of a live
`arena_from_slice` region, which that arena holds `mut`.
`ptr.write` evaluates the pointer, then the value, then the check:
when both operands can have effects the checker binds the pointer to a
temporary in an `unsafe` block first. Direct Wasm lowers `ptr.of` to the
frame slot that address-taken locals already get in linear memory (never
cached in a Wasm local), or to the data address of an array or slice, and
reads and writes through the wrapped 32-bit address after a null check.
Pointers are still a 64-bit word in IR and storage on every backend; the
target-sized word (4 bytes on wasm32) is not done.

The interpreter still rejects `extern "C"` (E212): it cannot execute native
objects. Foreign allocations are therefore covered by the sanitiser, not the
interpreter.

**Compiled backends.** Default builds emit no check for raw operations; that
is what the author bought with `unsafe`. `--check-unsafe` (all three
compiled backends) adds the checks that need no shadow state: R030 null and
R033 alignment before each access, and I2 `bool` validation (always on,
D5-1). Bounds, liveness and initialisation need shadow memory and come from:

- **Native**: the existing ASan+UBSan conformance build
  (`tools/checks/conformance.py:170-171`) with `--check-unsafe`. ASan sees the
  `memcpy` lowering as ordinary accesses. MemorySanitizer for I1 is an
  optional CI job, not a gate (it needs an instrumented libc).
- **Wasm**: linear memory has no sanitiser. Coverage is the interpreter run
  of the same fixture plus the differential comparison.

Every unsafe fixture in `tests/` runs under the interpreter; a fixture that
contains `extern "C"` runs under the sanitised native build instead.

## 8. Volatile and MMIO (U10)

Device registers need accesses the optimiser will not remove, merge, widen
or reorder. Crank provides that as a capability-shaped module, not a pointer
qualifier.

```uni
import "base:mmio"

fn uart_send(uart: mut mmio.Region, byte: u8) {
    while (mmio.read_u32(uart, 0x18) & 0x20) != 0 { }
    mmio.write_u32(mut uart, 0x00, byte as u32)
}

fn main_device() {
    unsafe { let uart = mmio.region(0x0900_0000, 0x1000) }
    ...
}
```

- `mmio.region(base: usize, len: usize) -> mmio.Region` needs `unsafe`: the
  author asserts that the range is device memory, mapped, and overlaps no
  guest allocation. `Region` is move-only, not copyable, not zeroable, and
  cannot be stored in buffer elements, like other capabilities (D3 E141,
  E144). `mmio.split(region, at)` divides one into two disjoint regions.
- `mmio.read_u8/u16/u32/u64(region, offset) -> uN` and
  `mmio.write_uN(mut region, offset, value)` are **safe**. Each performs
  exactly one access of exactly that width at `base + offset`, in program
  order relative to every other `mmio` call. `offset + N/8 <= len` and
  alignment to the width are checked: at compile time when the offset is a
  constant (**E373**), otherwise by a bounds trap. Reads take the region
  read-only, writes take it `mut`, so register write races are excluded by
  the existing exclusivity rule.
- No other operation is volatile. `ptr.read` over device memory is a rule
  violation (the region overlaps no allocation). There is no volatile
  pointer type and no volatile field.
- Volatile is not atomic and gives no cross-task ordering.
- Target gating: `base:mmio` needs a freestanding profile that grants raw
  addresses. Today the only freestanding profile is Wasm
  (`docs/reference/freestanding.md:1`), where linear memory holds no devices, so
  `mmio.region` is **E372** on both Wasm backends and in hosted native
  builds until a native freestanding target exists. Wasm programs reach
  devices through host imports (`HOST-ABI.md`).

## 9. Minimum that interop (D5) needs from this model

| D5 feature | Needs from this document | Slice |
| --- | --- | --- |
| `extern "C" type` by value (D5 slices 1-2) | nothing; no pointers involved | none |
| `Ptr`/`MutPtr`/`Opaque` and intrinsics (D5 slice 3) | sections 5.1-5.6: admitted pointees (E370), `base:ptr` names, P1-P4, A1-A4, memcpy lowering, checked `bool` | S1-S2 |
| Records read through pointers | U5 (no TBAA) so `ptr.cast(c, Header)` then `ptr.read` is defined; U7 | S2 |
| Callbacks (D5 slice 4) | pointer arguments obey A4 inside the callback; user data is `MutPtr(Opaque)`; no function/pointer casts (E377) | S2 |
| `take`/`give` (D5 slice 5) | I1-I2 for the returned triple; D5 validates it | S2 |
| WIT/WASI (D5 slices 6-9) | nothing: canonical ABI lifting is compiler-generated, not user `unsafe` | none |

D5 slice 3 should not land before S1 and S2 here; the rest of D5 is
independent of this document.

## 10. Lowering per backend

| Construct | Interpreter | Native C | Clang Wasm | Direct Wasm |
| --- | --- | --- | --- | --- |
| `unsafe { }` | plain block | plain block (today, `crank_lang/backends/c/backend.py:1266`) | plain block | plain block |
| `Ptr(T)` value | `(allocation, offset, mutable)` | `const T *` / `T *`; `Opaque` is `void` | same C, 4-byte pointer | `i32` |
| `ptr.read` / `write` | checked byte copy plus decode | `__builtin_memcpy(&tmp, p, sizeof tmp)`; aligned form adds `__builtin_assume_aligned` | same | `T.load`/`T.store` with natural alignment hint |
| `_unaligned` | same without R033 | plain `__builtin_memcpy` | same | load/store with alignment hint 0 |
| `ptr.offset` | offset add, R031 | `p + n` | same | `i32.add` of `n * size` |
| `ptr.cast`, `address`, `is_null` | retag / offset / test | C cast, `(uintptr_t)p`, `p == 0` | same | no-op, no-op, `i32.eqz` |
| `ptr.copy` | checked byte move | `__builtin_memmove` | same (runtime `memmove`) | `memory.copy` |
| `slice_from_raw` | slice over the allocation | slice descriptor `{p, n}` | same | pointer and length locals |
| `bool` read | R034 | compare and trap | same | compare and `unreachable` |
| `--check-unsafe` | always on | null and alignment tests before access | same | same |
| `extern "C"` call | E212 | direct call (today) | E212 | E212 |
| `mmio.read_uN` / `write_uN` | device model: byte array plus an ordered access log | `*(volatile uintN_t *)(base + off)` | E372 | E372 |

Notes:

- Lifting E212 for `unsafe` blocks that contain only `base:ptr` calls means
  splitting `reject_foreign_features` (`crank_lang/frontend/frontend.py:2085`) and the
  `_RAW_NATIVE_ONLY_SPELLINGS` fast path (`crank_lang/incremental/incremental_functions.py:40`),
  which today treat the word `unsafe` itself as native-only.
- The memory bound is unaffected: raw access allocates nothing, so
  `--memory-limit` (owner decision; today the flag in the tree is
  `--wasm-memory-pages`, `crank.py:215`) needs no pointer-specific rule.
  Foreign allocations are outside the guest bound, as they are today.
- Direct Wasm must write back a cached `mut` scalar before any `base:ptr`
  write only if a pointer could address it. Since locals are not addressable
  (section 5.2) and A1 forbids touching lent storage, no write-back is added.

## 11. Interaction with other designs

- **Memory (`docs/design/memory-design.md`, branch `docs/memory-design`).**
  `native_allocator` stays behind `unsafe` and moves to `vendor:` wrappers
  (its line 134). Arena, pool and slab internals in `base:` are the main
  in-tree user of `base:ptr` once they are written in Crank; until then
  they stay compiler runtime. Allocation failure remains `try` at the
  allocating call; no pointer operation allocates.
- **Concurrency (`docs/design/concurrency-design.md`).** Pointers and `mmio.Region`
  do not cross `spawn` (not in its type table, section 2.4). A1 and A2 are
  the single-task form of its lend rule; R035 shares its oracle. Atomics stay
  deferred there, so this model defines no atomic or racy access: a data race
  through raw pointers is a violation of A1.
- **Collections (`docs/reference/collections.md`, branch `feat/collections`).** The
  roots `base:`, `core:`, `vendor:` carry rule U13. `base:ptr` and
  `base:mmio` are new `base:` modules; no existing `core/*.crk` file
  moves or changes.
- **Traits (`feat/traits-2`).** `Ptr(T)` implements no trait and cannot be
  a `dyn` capture or an erased value. A generic `fn f(comptime T: Type)`
  may form `Ptr(T)`; admissibility (E370) is checked after substitution,
  like other layout rules (`SPEC.md:74`). There is no `Send`-style marker
  trait.
- **Interop (D5).** Section 9. Renames D5's bare intrinsics to `base:ptr`
  functions and adds `of_mut`, `copy`, the `_unaligned` pair,
  `address`, `equal`, `size_of`, `align_of`.
- **Typed errors (`docs/typed-errors-design`).** No pointer operation
  returns an error, so there is no interaction beyond wrappers returning
  `E!T`.

## 12. Comparison

| Topic | Crank (this design) | C | Rust | Go | Zig | Odin |
| --- | --- | --- | --- | --- | --- | --- |
| Unsafe marker | lexical block; disables no check | none | `unsafe` block/fn; borrow checker still on | `import "unsafe"` | none; safety-checked build modes | none; directives |
| Pointer arithmetic | `ptr.offset`, in bounds | operators, in bounds | `add`/`offset`, in bounds | `unsafe.Add` | many-item pointers | `[^]T` or `ptr_offset` |
| Type-based aliasing | none | effective-type rule | none | none | none | none |
| Exclusivity | `mut` loans, extended to raw access | `restrict`, opt-in | `&mut` noalias | none | `noalias` parameter, opt-in | `#no_alias`, opt-in |
| Integer to pointer | only `mmio.region` | cast | exposed / strict provenance APIs | six listed patterns | `@ptrFromInt` | cast |
| Uninitialised | forbidden to read | indeterminate | `MaybeUninit` | zeroed | `undefined` | zeroed, `---` opts out |
| Volatile | `mmio.Region` functions | qualifier | `read_volatile`/`write_volatile` | none | `volatile` pointer | `intrinsics.volatile_load` |
| Dynamic checker | interpreter, ASan/UBSan | sanitisers | Miri | `-race`, checkptr | safe-mode checks | bounds checks |

Sources and what was verified:

- **Rust.** Fetched https://doc.rust-lang.org/std/ptr/index.html : a pointer
  is an address plus a provenance "defining the memory it has permission to
  access"; strict provenance APIs "are intended as substitutes for casting a
  pointer to an integer and back"; valid pointers "are not necessarily
  properly aligned"; "For memory accesses of size zero, every non-null
  pointer is valid". Fetched
  https://doc.rust-lang.org/reference/behavior-considered-undefined.html :
  the list includes data races, access "based on a misaligned pointer",
  "Breaking the pointer aliasing rules", and "Producing an invalid value"
  (`bool` must be 0 or 1). Crank takes provenance, the one-way address
  (U3) and validity-on-read (I2) from here, and differs on P4 (null is fine
  for zero size) and on having no `MaybeUninit`. Unverified: Miri and
  Stacked/Tree Borrows as the checker (https://github.com/rust-lang/miri),
  `read_volatile` (https://doc.rust-lang.org/std/ptr/fn.read_volatile.html),
  absence of TBAA (https://doc.rust-lang.org/nomicon/).
- **Go.** Fetched https://pkg.go.dev/unsafe : six valid `unsafe.Pointer`
  patterns, among them "Conversion of a Pointer to a uintptr (but not back to
  Pointer)"; `Slice`, `SliceData`, `String`, `Add` signatures.
  `ptr.slice_from_raw` and `ptr.of` are the analogues of `unsafe.Slice`
  and `unsafe.SliceData`. Fetched
  https://go.dev/doc/articles/race_detector : `-race` reports data races on
  executed paths; the page does not mention checkptr. Unverified: the
  `-d=checkptr` instrumentation and that it is enabled with `-race`
  (https://pkg.go.dev/cmd/compile).
- **Zig.** Fetched https://ziglang.org/documentation/master/ (page
  truncated by the fetcher): `volatile` is a pointer property, "unrelated
  to concurrency and Atomics"; pointer types "may explicitly specify an
  alignment"; `undefined` "could be anything", and debug and safe modes
  write `0xaa`; `@ptrFromInt` converts an address. Unverified: `noalias`
  parameters, `@alignCast` safety check, `allowzero`, no TBAA. Crank
  differs by making volatile a property of the operation and region, so a
  non-volatile access to a register cannot be written.
- **Odin.** Fetched https://odin-lang.org/docs/overview/ : "Unlike C, `^T`
  pointers do not support pointer arithmetic"; use `[^]T` or `ptr_offset`
  and `ptr_sub` from `base:intrinsics`; `---` "is not a contract in that
  all memory is uninitialized, but that it may be"; `#no_bounds_check`
  toggles checks per block; `volatile_load` is an intrinsic. Unverified:
  `#no_alias`, `volatile_store`, no TBAA. Crank follows Odin's "no
  arithmetic on the plain pointer" and the `base:` placement, and rejects a
  per-block bounds-check switch (U1).
- **C.** Unverified, from memory of C11 (N1570,
  https://www.open-std.org/jtc1/sc22/wg14/www/docs/n1570.pdf): 6.5p7
  effective type, 6.5.6p8 in-bounds arithmetic, 6.7.3p7 `volatile`, 6.7.3.1
  `restrict`. The native lowering must stay inside these, which is why U5
  uses `memcpy` and P1 mirrors 6.5.6p8.
- **Others, unverified.** Swift `UnsafePointer` binds memory to a type
  (https://developer.apple.com/documentation/swift/unsafepointer); Crank's
  untyped bytes avoid that state. Ada represents registers with address
  clauses and `Volatile` aspects
  (http://www.ada-auth.org/standards/22rm/html/RM-C-6.html). CHERI enforces
  provenance in hardware
  (https://www.cl.cam.ac.uk/research/security/ctsrd/cheri/); U3's one-way
  address keeps Crank portable to it.

## 13. Slice plan

Each slice lands on all four backends with differential fixtures and one
count-gated benchmark, and changes no count in programs that do not use it
(`ROADMAP.md:57-60`).

| Slice | Scope | Depends on | Measurable exit |
| --- | --- | --- | --- |
| S0 | SPEC text for U1, the may/may-not list, W370; no behaviour change except the warning | none | W370 fixture; `python3 tools/bench/bench_changed.py --base origin/dev --candidate HEAD --samples 1 --max-count-increase 1` reports zero changed counts |
| S1 | `Ptr`/`MutPtr`/`Opaque` types, E370, safe `base:ptr` functions, interpreter allocation model with R030-R032; E212 narrowed to `extern` | S0, collections roots | one rejection fixture per code; emitted C and Wasm byte-identical for every existing example (hash comparison in the fixture) |
| S2 | `ptr.of`, `of_mut`, `read`, `write`, `offset`, `cast`, `copy`, the `_unaligned` pair on four backends; loan taken by `of_mut`; R033-R035 | S1 | benchmark `ptr-sum` (sum a `[]u32` through `ptr.read` + `ptr.offset`) executes no more instructions than the indexed C loop on native and no more than Clang Wasm on Direct Wasm, by `tools/bench/bench_changed.py` and `tools/profiling/wasm_instruction_profile.py`; emitted native loop contains one load and no `memcpy` call (`objdump` check in the fixture) |
| S3 | `slice_from_raw`, `mut_slice_from_raw`, block origin, E371; unblocks D5 slice 3 | S2 | escape fixtures rejected; D5 `checksum` example passes native and the sanitised build |
| S4 | `--check-unsafe` on the three compiled backends; conformance runs unsafe fixtures under it with ASan/UBSan | S2 | each of R030 and R033 has a fixture that traps identically on four backends; default-build counts unchanged by the flag's existence |
| S5 | E374 (`core:` has no `unsafe`), E377, Safety-comment listing in tooling | S1, D6 | `rg -n "unsafe" core/` is empty and enforced by a test |
| S6 | `base:mmio`: `Region`, E372, E373, interpreter device model, native volatile lowering | S1, a native freestanding target | fixture asserts the ordered access log in the interpreter equals the count of volatile loads and stores in the emitted object (one per call, none merged at `-O3`) |

S0-S3 are what D5 needs. S6 is blocked on a target that does not exist and
should not be scheduled before it.

## 14. Diagnostic codes

The registry in `docs/design/design-order.md` section 3 (branch
`docs/design-order`) is stale: several designs written in parallel collided
on the ranges after E309. The coordinator assigned this design
**E370-E379 and W370-W379** on 2026-12-10 (interop keeps E320-E329). The
registry is not edited here; the owner adds the row.

| Code | Meaning |
| --- | --- |
| E370 | pointee type not admitted in `Ptr(T)`/`MutPtr(T)` (owner, slice, `str`, error union, enum, context, capability, ordinary record) |
| E371 | raw-derived slice escapes its `unsafe` block (returned, stored, captured by `defer` past the block) |
| E372 | `base:mmio` on a target or profile without raw addresses |
| E373 | constant `mmio` offset out of the region or misaligned for the access width; region with zero length or overflowing range |
| E374 | `unsafe` block or `extern` declaration in a `core:` module |
| E375 | `base:ptr` unsafe operation outside lexical `unsafe` when D5's E214 is not yet in the tree (S1-S2 only; folds into E214 when D5 slice 3 lands) |
| E376 | reserved |
| E377 | cast between a pointer and a function or `CFn` |
| W378, E378 | unverified raw offset, escalated by `--strict-unsafe` |
| W379, E379 | raw slice argument may overlap a writable loan, escalated by `--strict-unsafe` |
| W370 | `unsafe` block containing no operation that needs it |

Existing codes kept as they are: E210, E211, E212 (narrowed in S1 to
`extern` and `native_allocator`), and D5's E213-E217. Runtime traps
invalid_pointer-R035 are in section 7.

## 15. Open questions for the owner

1. **Is `--check-unsafe` on in non-release builds by default?**
   Recommendation: yes. Debug builds are `-O0` already (`crank_lang/backends/c/backend.py:1740`),
   two compares per raw access are invisible there, and release stays
   unchecked. This matches Zig's safe modes without adding a build mode.
2. **Should `ptr.address` require `unsafe`?** Recommendation: no. It reads
   no memory and cannot be turned back into a pointer. The cost is that
   address values make output non-deterministic across backends; fixtures
   must not print them, and a lint can flag it.
3. **Reading unwritten foreign memory (I1): forbid, or define as "any stable
   byte"?** Recommendation: forbid. A "frozen byte" rule needs LLVM `freeze`
   on every raw load in emitted C, which C cannot express, and the interpreter
   would have to invent values. Forbidding costs nothing and is checkable
   (R034).
4. **E214 scope versus E375.** Recommendation: land D5's E214 with S2 instead
   of introducing E375, if the owner accepts pulling that one diagnostic
   forward from D5 slice 3. E375 exists only so S1-S2 do not depend on D5.
5. **Native freestanding target for `base:mmio`.** Recommendation: do not
   schedule S6 until a bare-metal native target is on the roadmap; keep the
   section as the reserved design so `volatile` is never added as a pointer
   qualifier in the meantime.
6. **Applications using `unsafe` directly.** Recommendation: allow, reported
   by D6 (E805 for dependencies, a listing for the root package). Restricting
   `unsafe` to `vendor:` would force every experiment into a collection
   root for no added safety.
7. **`restrict` on raw-derived `mut` slices.** Recommendation: not now.
   A1 makes it sound, but aggregate `restrict` already measured as a loss
   (`crank_lang/backends/c/backend.py:206-207`); revisit with ROADMAP next action 2 and counts.
