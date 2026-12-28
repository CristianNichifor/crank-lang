# Interop design, phase 5: full C interop and library packages at zero overhead

Status: partly built.

- Built: pinned bitcode (C1), C records and slices (C2), pointers and opaque handles (C3), callbacks
  (C4), `c.errno` (part of C5) and `crank bindgen` (C6): SPEC.md "Native scalar C imports", "base:c
  types, pointers and callbacks" and "Declarations from a C header". WASI preview 1 hosts for
  `core:io` and `core:fs` (W2). C exports and `--component` came from section 2.5: SPEC.md "C
  exports" and "Component exports". The [native packet report](../reference/c-interop.md#visiting-packets-during-one-c-call)
  combines a C2 progress record with C4 callbacks. It borrows one report across
  a series of synchronous visits and stops on a failed checksum.
- Not built: `take` and `give` contracts, the `vendor:` packages (V1, V2), user imports with `extern
  "wasm"` (W1), C packages on Wasm (W3) and the canonical ABI for native code (W4).

Written 2026-12-10, with one measurement prototype (`tools/interop_call_overhead.py`). This is the
one interop design. It supersedes the earlier D5 version of this file (branch `docs/design-interop`,
1b1ae1e, merged here), which is kept verbatim as appendix A: "D5 section n" means appendix A section
n and "D5 slice n" a row of its implementation plan. This document keeps D5's surface and codes
E213-E217 where it names them, and D5's decisions D5-1 to D5-3 (section 8). It adds what D5 leaves
open: a measured overhead target, cross-language inlining, status-to-error wrappers, user Wasm
imports, the WASI 0.1 / 0.2 choice and `vendor:` packages. Section 7 lists every place where this
document changes D5.

Sources carry a URL. A claim marked **(unverified)** is from memory and was
not fetched while writing; a claim marked **(fetched 2026-12-10)** was read
from the URL on that day.

## 0. Starting point and goal

Today ([docs/reference/c-interop.md](../reference/c-interop.md), [SPEC.md](../../SPEC.md) "Native scalar C
imports"): native-only `extern "C"` functions with `i32 u32 i64 u64 f32 f64`
and `[]u8` / `mut []u8` parameters, scalar results, lexical `unsafe`, trusted
ELF `.o` / `.a` inputs with LLVM bitcode rejected. No records, pointers,
callbacks, user Wasm imports, WASI or Component Model. `vendor:` is a
collection name with no build meaning.

Goal: a C library used from Crank costs what it costs from C. Concretely:

1. **Call:** a foreign call that Clang would inline in a C program is inlined
   in a Crank program. Otherwise it is one `call` with the platform C ABI and
   no conversion, copy or allocation.
2. **Data:** records, slices and pointers cross by layout identity. A copy
   happens only where the foreign side demands a different representation
   (NUL-terminated strings, another component's linear memory) and the copy is
   written in the source as a call that names its destination.
3. **Checks:** a safe wrapper adds only the checks that make it safe (null
   test, status test, length test). Each is a `try` at the line that can fail.
4. **Build:** a package builds offline from content-pinned inputs, bit for
   bit, with no registry and no build scripts.

### 0.1 Measured: what a scalar extern call costs today

Loop `acc = kernel(acc, i)` with `kernel(a, b) = (a ^ b) & 1048575`, built
`--release` (Clang 22.1.8, `-O3`, x86-64). User-space instructions from
`perf_event_open` (`native_instruction_profile.count`); the per-iteration
figure is the slope between 1 000 000 and 3 000 000 iterations, so process
start-up cancels.

Command: `python3 tools/interop_call_overhead.py`
Artifact: `outputs/interop-call-overhead/report.json` (run of 2026-12-10 on
`3db5a65`; `outputs/` is ignored by git, rerun the command to reproduce).

| Variant | Instructions at 1M | at 3M | Instructions / iteration | Branches / iteration |
| --- | ---: | ---: | ---: | ---: |
| `guest`: kernel written in Crank | 1 012 767 | 3 487 763 | 1.24 | 0.05 |
| `extern`: kernel in an ELF `.o` behind `extern "C"` | 12 237 777 | 36 237 781 | 12.00 | 3.00 |
| `extern-thin`: same with `--native-lto thin` | 12 237 740 | 36 237 744 | 12.00 | 3.00 |
| `lto-what-if`: emitted `module.c` + `kernel.c`, `clang -O3 -flto` | 1 012 862 | 3 487 859 | 1.24 | 0.05 |

Reading:

- An opaque scalar extern call costs **12.00 instructions per iteration
  against 1.24** for the same kernel in Crank, 9.7 times more on this loop.
- The 12 are, from `objdump -d outputs/interop-call-overhead/extern-1000000/program`
  (`u_function_2` and `interop_kernel`): 2 stores of the reentry marker
  `uni_foreign_active`, 2 argument moves, `call` + `ret`, 3 kernel
  instructions, 3 loop instructions. The guest loop is below 3 per iteration
  because Clang unrolls it once the kernel is visible.
- `--native-lto thin` changes nothing: the foreign object is ELF machine
  code, so the link-time optimiser cannot see into it.
- The what-if build is not a supported build. It compiles the C that the
  `extern` variant emitted together with the kernel source under `-flto`.
  It matches the guest count to within 100 instructions in total, **with the
  reentry marker still in the source**: once the callee is visible, LLVM proves
  it cannot reach a guest entry and deletes both stores. So admitting pinned
  bitcode (section 1.8) closes the whole gap and needs no "trust me, this
  does not reenter" annotation.
- Not measured here: record, pointer or callback calls (they do not exist
  yet), other CPUs, wall time. Slices C1-C6 each add their own row.

## 1. C

All C forms stay native-only (E212) on the interpreter, Clang Wasm and Direct
Wasm, as today. Section 2.1 gives the Wasm route for C libraries.

### 1.1 Where the names live

D5 spells the pointer operations as bare intrinsics (`ptr_read`). The owner
decision of 2026-12-10 makes calls qualified and puts the freestanding runtime
in `base:`. So the C layer is one module, `import "base:c"`, which binds `c`:

| Name | Meaning | Needs `unsafe` |
| --- | --- | --- |
| `c.Ptr(T)`, `c.MutPtr(T)` | non-null C pointer, read-only / writable | to use, not to hold |
| `c.NullablePtr(T)`, `c.NullableMutPtr(T)` | C pointer that may be null | to use |
| `c.Opaque` | C `void` or an incomplete type; only behind a pointer | - |
| `c.Fn(fn(A..) -> R)` | C function pointer (D5 `CFn`) | to call |
| `c.non_null(p) -> c.Error!c.Ptr(T)` | the null test; fails with `c.Error.Null` | no |
| `c.read`, `c.write`, `c.offset`, `c.cast` | load, store, arithmetic, retype | yes |
| `c.pointer_of(slice)` | first-element pointer of a slice | yes |
| `c.slice_from(p, count)`, `c.mut_slice_from(p, count)` | borrowed slice over foreign memory | yes |
| `c.function_of(name)` | address of an `extern "C" fn` with a body (D5 `c_fn`) | no |
| `c.errno()` | the calling thread's `errno` as `i32` | yes |
| `c.size_of(T)`, `c.align_of(T)` | layout constants of a C-layout type | no |

Each lowers to one C expression. None calls a runtime function.

### 1.2 Records with C layout

Keep D5 section 1: `extern "C" type Name { field: T, ... }`, fields in
declaration order, C layout for the target, never reordered, by-value
parameters and results, `[]T` / `mut []T` of admitted `T` as pointer plus
element count. The emitted C is a `struct` with the same fields, so passing one
by value is the platform ABI's own register or stack passing: zero added
instructions. `_Static_assert` on `sizeof`, `_Alignof` and every `offsetof`
goes into `module.imports.h`; with a header (`--foreign-header`, or the header
pinned in a vendor manifest) the same asserts are compiled against the real C
definition. Invalid layout is **E213**. Unions and bitfields stay excluded
(D5-3); binding generation reports them as skipped.

"repr(C)" in Rust terms is the same guarantee: field order, size and alignment
as the platform C ABI defines them
(https://doc.rust-lang.org/reference/type-layout.html#the-c-representation,
**unverified**).

### 1.3 Opaque handles

An incomplete C type (`struct z_stream_s;`, `FILE`) is declared
`extern "C" type Stream;` with no body. It has no size, cannot be a value, a
field or a slice element, and appears only as `c.Ptr(Stream)` /
`c.MutPtr(Stream)`. Distinct declarations are distinct types, so a
`c.MutPtr(Stream)` is not accepted where a `c.MutPtr(Deflater)` is expected;
`c.cast` (unsafe) converts. This is stricter than D5's single `Opaque`, costs
nothing at run time and is what a header generator needs to keep handle types
apart. `c.Opaque` remains for `void *`.

A safe wrapper never exposes the pointer. It exposes an owner record declared
in the vendor module whose single field is the pointer and whose drop calls the
C destructor (section 3.4). The owner is one machine word.

### 1.4 Raw and nullable pointers

Keep D5 section 2 (pointers only under lexical `unsafe`, no borrow origin, no
ownership, E214 for a pointer in a safe signature, raw-derived slices borrow
from the enclosing `unsafe` block) with one change: **nullability is in the
type**.

- `c.Ptr(T)` / `c.MutPtr(T)` are non-null. `c.NullablePtr(T)` /
  `c.NullableMutPtr(T)` may be null. All four are one pointer in the C
  prototype; the nullable forms use the null address as their empty state, so
  there is no tag word.
- The only way from nullable to non-null is `try c.non_null(p)` (or
  `c.non_null(p) catch ...`). It is a compare and a branch. This is the one
  failure rule applied to pointers: the null test is a `try` at the line where
  the pointer can be null. Reading, writing, offsetting or passing a nullable
  pointer where non-null is required is **E218**.
- A non-null pointer converts to the nullable form implicitly at a foreign
  call argument. `c.null(T)` is the null constant.
- A foreign function declared to return `c.Ptr(T)` that returns null is the
  unsafe author's contract violation, like any wrong prototype. Binding
  generation therefore emits the nullable form for every pointer result and
  parameter unless the header says otherwise (`_Nonnull`,
  `__attribute__((nonnull))`, `returns_nonnull`).

Zig makes the same choice: `?*T` is pointer-sized with null as the empty
state (https://ziglang.org/documentation/master/#Optional-Pointers,
**unverified**).

### 1.5 Callbacks and the no-reentry rule

Keep D5 section 3: an `extern "C" fn` with a body has the C calling convention
and a stable symbol; it declares no `using`, no generic parameters and no
`E!T` result, so every fallible line in it is handled there with `catch`. A
trap in a callback aborts the process and never unwinds through C frames.
Invalid callbacks are **E215**.

How this meets the no-reentry rule. Today a public guest entry traps while
`uni_foreign_active` is set. The rule exists because a foreign call suspends
a guest frame that may hold exclusive loans and half-updated owners; entering
the public API again could observe them. A callback is safe against that for
structural reasons, which the checker enforces:

1. **A callback is not a public entry.** Public entries keep trapping while a
   foreign call is active. The callback symbol is the only door, and it opens
   only when the per-thread depth is above zero (D5's depth counter): it was
   reached from a foreign call this runtime made, on this thread.
2. **A callback has no ambient state.** Crank has no mutable globals, and a
   callback takes no capabilities and no allocator. Everything it can touch
   arrives through its C parameters, and reaching guest data through a
   `c.MutPtr(c.Opaque)` user-data parameter is an `unsafe` cast. So safe code
   cannot alias a loan held by the suspended frame; unsafe code can, and that
   is the author's contract, stated in the wrapper.
3. **A callback that allocates names its allocator**, and gets it through user
   data. There is no implicit context to inherit.
4. **Retained callbacks** (C stores the pointer and calls later) work when the
   later call happens inside another foreign call on the same thread, for
   example `event_loop_run()`. A call from another thread, or after the
   runtime returned to its host, traps on the depth check.

Cost. The depth check is one load, one test and two stores per callback
entry, and the marker is two stores per foreign call (2 of the 12 instructions
in section 0.1). Under bitcode LTO both disappear when the callee is inlined
and remain when it is not, which is when they are needed. **Estimate**, to be
measured by slice C4: at most 4 added instructions per callback entry over a
C-to-C indirect call.

There are no closures at the boundary; state travels through user data. D1's
closures do not cross C (docs/design/design-order.md, D5 row).

### 1.6 `errno` and status codes to error enums in safe wrappers

No new syntax. A wrapper is ordinary code: call, test, `fail`.

```uni
// vendor/posix/file.crk  (illustrative; the collection syntax is feat/collections)
import "base:c"

pub error Error { Interrupted = "interrupted", NoSpace = "no space left", Failed = "write failed" }

extern "C" fn write(fd: i32, bytes: []u8) -> i64;   // ssize_t write(int, const void *, size_t)

export fn write_some(fd: Descriptor, bytes: []u8) -> Error!usize {
    unsafe {
        let written = write(fd.number, bytes)
        if written < 0 { fail from_errno(c.errno()) }
        return written as usize
    }
}
```

Rules that keep it correct and free:

- `c.errno()` lowers to the C `errno` lvalue read. It must be the first foreign
  operation after the call it reports on, in the same `unsafe` block; any other
  order is **E219**. The read is on the failure branch only, so the success
  path pays one compare and one branch, the same as the C caller's
  `if (n < 0)`.
- An error is a code of the wrapper's own error enum. `from_errno` is a guest
  function that maps the number to a variant, so a failure allocates nothing.
- Libraries that return their status directly (zlib `Z_BUF_ERROR`, SQLite
  result codes) use the same pattern without `c.errno()`.
- The caller writes `try posix_file.write_some(fd, bytes)`. Nothing is sticky:
  the foreign status is converted at the call line and never stored for a
  later check (owner decision, evidence `perf/slab-reserve-proof` d70cb4f).
- NUL-terminated strings are the one unavoidable copy on the C side: a Crank
  slice is pointer plus length with no terminator. `c.terminated_in(mut scratch, text) -> Error!c.Ptr(u8)`
  copies into caller-named storage and fails when it does not fit or `text`
  contains a zero byte. Wrappers should prefer length-taking C entry points
  where the library has them.

Ownership transfer keeps D5 section 4 (`take` / `give ... in A`, E216).

### 1.7 Header-driven binding generation

Keep D5 section 5 and pin it:

- `./crank bindgen HEADER --match PATTERN -o FILE.crk` runs
  `clang -Xclang -ast-dump=json -fsyntax-only` and writes Crank declarations.
  It runs **offline and by hand**, never during a build.
- The output starts with a provenance comment: header SHA-256, every included
  project header's SHA-256, `clang --version`, target triple, the exact flags
  and the match pattern. `crank bindgen --check FILE.crk` regenerates and
  compares; a difference is **E324**. CI runs the check; a build does not.
- The output lives under the package in `vendor:` and is committed. Reviewers
  see the diff when a header changes.
- It emits declarations only: C-layout records with their asserts, opaque
  types, nullable pointers, `extern "C" fn` prototypes, integer `enum` and
  `#define` integer constants. It emits a comment with the reason for each
  skipped declaration: variadic, union, bitfield, `long double`, function-like
  macro, inline function. Safe wrappers are written by a person.

Comparison: Rust bindgen "automatically generates Rust FFI bindings to C and
C++ libraries" (https://rust-lang.github.io/rust-bindgen/, **fetched
2026-12-10**); that it parses through libclang and is commonly run from
`build.rs` at build time is **unverified**. Zig `translate-c` / `@cImport`
translate at build time
(https://ziglang.org/documentation/master/#C-Translation-CLI, **unverified**).
Crank generates offline so a build needs no header parser and no libclang.

### 1.8 Cross-language inlining: pinned LLVM bitcode

Section 0.1 shows that the whole 12-to-1.24 gap is the opaque object, and that
`--native-lto thin` over ELF objects recovers none of it. So:

- `--foreign-object` (and a vendor manifest) accepts LLVM bitcode objects and
  archives of bitcode members when the build uses `--native-lto thin|full`.
  Without LTO, bitcode stays rejected as today.
- **Pin.** The bitcode must come from the same Clang the build uses: the
  producer string, target triple and data layout read from the module
  (`llvm-bcanalyzer` / `llvm-dis` identification block) must equal those of
  the Clang recorded in `module.native.json`. A mismatch is **E322**, before
  linking. LLVM bitcode is not stable across major versions for this use;
  Rust's cross-language LTO guide requires that all objects come from
  LLVM-based toolchains "using the same LTO mode: either thin LTO or fat LTO"
  (https://doc.rust-lang.org/rustc/linker-plugin-lto.html, **fetched
  2026-12-10**) and tabulates matching rustc/Clang versions (**unverified**
  detail of the same page).
- The simplest way to satisfy the pin is to not ship bitcode at all: a vendor
  package ships C **sources**, and the build compiles them with its own Clang
  to bitcode in the content-addressed native cache (section 3.3). Prebuilt
  bitcode is the exception for closed inputs.
- The `-O0` debug build and non-LTO release keep ELF objects and the 12
  instruction call. Zero overhead is a property of `--release --native-lto`.
- Mixed-flag hazards are the wrapper author's to pin in the manifest:
  `-ffp-contract=off -fno-fast-math` must match the guest's so inlining
  cannot change floating-point results, and the stack protector stays on
  (ROADMAP decision).

ThinLTO background: https://clang.llvm.org/docs/ThinLTO.html (**unverified**).

## 2. Wasm

### 2.1 C libraries on Wasm

E212 keeps `extern "C"` native-only at first. The later route for Clang Wasm
is the same as native: compile the pinned C sources to `wasm32` objects and
link them with `wasm-ld` into the **same module**, sharing one linear memory.
Then a `[]u8` argument is two `i32` values and no copy, exactly as between
two Crank functions. Direct Wasm has no linker, and the interpreter has no C;
both keep rejecting with E212. That breaks four-engine parity for any program
that imports a C package, which is why vendor packages are a separate
conformance tier (section 3.5) and nothing in `base:` or `core:` may depend on
one.

### 2.2 User-declared imports and exports

```uni
extern "wasm" fn now_ms() -> i64 from "clock";              // import clock.now_ms
extern "wasm" fn log(text: []u8) from "console";            // (i32 ptr, i32 len)
export fn handle(request: []u8, response: mut []u8) -> i32  // existing export form
```

- Admitted types: `i32 u32 i64 u64 f32 f64`, and `[]u8` / `mut []u8` as
  pointer and length into the guest's linear memory. The host reads or writes
  guest memory in place: **no copy on the Crank side**. Whether the host
  copies is the host's business (a JavaScript `TextDecoder` does).
- The import module name is the string after `from`; the field name is the
  declared name. A call needs `unsafe`: the host is trusted code.
- Imports obey the reentry rule as C does. A host function that calls back
  into an export while the import is active traps. Both Wasm backends already
  need the marker for this; cost is two `global.set` per import call
  (**estimate**, slice W1 measures it with `tools/profiling/wasm_instruction_profile.py`).
- Parity: an import has no meaning on the interpreter or native. A program
  with user imports builds for Wasm only; other engines reject it with
  **E321**. Malformed or duplicate declarations are **E320**. The one import
  set that all four engines implement is WASI (next section), through D3's
  host adapter (decision D5-2).
- Exports keep [HOST-ABI.md](../../HOST-ABI.md). This slice adds no export form.

### 2.3 WASI 0.1 (preview 1) or 0.2 (preview 2)

| | WASI 0.1 "preview 1" | WASI 0.2 "preview 2" |
| --- | --- | --- |
| Shape | core module importing `wasi_snapshot_preview1` functions | component with WIT worlds (`wasi:cli`, `wasi:filesystem`, ...) |
| Data | pointers and lengths into the caller's own linear memory (`fd_write` takes an iovec array) | canonical ABI: strings and lists are lifted from one memory and lowered into another |
| Guest-side copies | none; the host reads guest memory | one per string or list per crossing; results are allocated in the guest through `cabi_realloc` |
| Tooling to emit | none beyond imports; Direct Wasm can emit it | component binary format, `wasm-tools component new` or own encoder |
| Hosts | Wasmtime, Wasmer, WAMR, Node `node:wasi`, browser shims | Wasmtime; others in progress |
| Status | frozen, no new features | released January 2024; 0.3 adds native async |

Every cell in the "Hosts" and "Status" rows is **unverified** (from memory;
https://wasi.dev and https://github.com/WebAssembly/WASI/blob/main/docs/Preview2.md
were not fetched; https://wasi.dev/interfaces returned 404 on 2026-12-10).
The ABI rows follow from the specifications:
https://github.com/WebAssembly/WASI/blob/main/legacy/preview1/docs.md
(**unverified**) and the canonical ABI below.

Recommendation, as a change to D5's order (D5 slices 7-9 go straight to 0.2):

1. **0.1 first**, as a fixed set of `extern "wasm" ... from "wasi_snapshot_preview1"`
   declarations inside `core:`'s host adapter. It is the zero-copy form, both
   Wasm backends can emit it with no new tooling, and it gives `core:fs` /
   `core:io` a real Wasm host.
2. **0.2 by adapter**: wrap the 0.1 module with the standard preview1 adapter
   (`wasm-tools component new --adapt wasi_snapshot_preview1=...`,
   https://github.com/bytecodealliance/wasm-tools, **unverified**), offline
   and pinned like any vendor input. No compiler work.
3. **Native canonical ABI** (D5 slices 7-9) only when a program must import or
   export a non-WASI WIT interface.

### 2.4 Component Model: where copies are unavoidable

Components are shared-nothing: each has its own linear memory, and no
component can address another's. From the canonical ABI
(https://github.com/WebAssembly/component-model/blob/main/design/mvp/CanonicalABI.md,
**fetched 2026-12-10**): lifting then lowering "appears to create an
intermediate copy", but an implementation can "fuse lifting and lowering into
a single direct copy from the source linear memory" into the destination, and
destination memory is obtained through the callee's `realloc`. The document
names lazy lowering only as a future idea.

So, per crossing between two components (or component and host):

| WIT value | Cost |
| --- | --- |
| integers, floats, `bool`, `char`, enums, flags | flattened to core values; no memory traffic |
| records and tuples of the above | flattened to core parameters up to the flat limit (16 parameters, 1 result: **unverified**), beyond that spilled to memory and copied |
| `string`, `list<T>` | **one copy of the contents, unavoidable**, plus one `realloc` call in the receiver; a string may also be transcoded when the two sides chose different encodings |
| `own<R>`, `borrow<R>` resources | one `i32` handle; the data stays where it is |

Consequences for Crank:

- **A library is a module, not a component.** Crank modules, and C packages
  linked by `wasm-ld`, share one linear memory; a `[]T` between them is a  pointer and a length and is never copied. Components are deployment
  boundaries between mutually distrusting parts, chosen by the person who
  ships, not by the person who imports a library.
- Crank picks UTF-8 as its canonical string encoding, so a UTF-8 peer costs a
  copy and no transcode.
- The receiver's `cabi_realloc` is an allocation Crank did not write at the
  call line. There is no arena syntax until a result can own memory (v1
  results hold no lists). For an `export extern "C" fn` built with
  `--component` (section 2.5) the generated `cabi_realloc` traps past its
  bound, which is the same bound `--memory-limit` enforces. A WIT construct
  with no mapping is **E217**.
- To move bulk data across a component boundary without the copy, pass a
  resource handle and stream through it. That is an API choice the wrapper
  author makes visible; the ABI cannot hide it.

### 2.5 One export description, four outputs (F15)

Decided 2026-12-16. There is no new syntax and no `export "wit"`: the component
is a `--component` build mode of `export extern "C" fn`. The compiler builds
one export description of those functions, and it feeds every output:

| Output | Notes |
| --- | --- |
| C header `module.h` | no source-location comments |
| C++ header `module.hpp` | needs C++23. RAII wrappers over owned handles (the destructor calls the export's free), `std::span` for slices, `std::expected` for `E!T`, `static_assert` of size and alignment from the same build. No public aggregate layout promise. A `// file.crk:line` comment per declaration, here only |
| WIT | the component's world |
| manifest | the existing module manifest |

The C++ header is not `crank bindgen --lang=cpp`: bindgen means C header to
Crank. The compiler has its own component encoder; `wasm-tools` is an optional
validator in CI and no build step. The preview 1 adapter of section 2.3 wraps a
0.1 module and does not close F15. Not built: wrappers for Rust, Go, Python or
TypeScript beyond the C header and WIT, C++ exceptions, and C++ import.

## 3. `vendor:` packages

`vendor:` holds audited, content-pinned wrappers of C (later Wasm) code.
There is no registry and no resolver: a package is a directory under a
collection root named on the command line or in the project configuration
(`feat/collections`), and `import "vendor:zlib"` binds `zlib`.

### 3.1 Layout

```text
vendor/zlib/
  zlib.crk            the safe API; file = module; the only exported surface
  raw.crk             crank bindgen output: extern declarations, records, constants
  package.json        manifest (below)
  c/                  upstream sources and headers, unmodified
```

### 3.2 Manifest

`package.json` (JSON because the compiler already reads and writes JSON
artifacts and Python needs no extra parser):

```json
{
  "format": "crank.vendor-package.v1",
  "name": "zlib",
  "upstream": {"version": "1.3.1", "origin": "https://zlib.net/zlib-1.3.1.tar.gz",
               "archive_sha256": "<64 hex>"},
  "sources": [{"path": "c/inflate.c", "sha256": "<64 hex>"}],
  "headers": [{"path": "c/zlib.h", "sha256": "<64 hex>"}],
  "bindings": {"path": "raw.crk", "header": "c/zlib.h", "match": "inflate*|z_stream*"},
  "c_flags": ["-std=c11", "-DZ_SOLO"],
  "targets": ["x86_64-linux-gnu"]
}
```

- `origin` is a record of where the bytes came from. No tool in the build
  path opens it. A person fetches and unpacks; `crank vendor verify` rehashes
  every listed file and the bindings provenance (section 1.7).
- Every C source and header that the build reads is listed with its SHA-256.
  An unlisted file under `c/`, a missing file or a hash mismatch is **E323**.
- `c_flags` is a closed list: language standard, `-D`, `-U`, `-I` inside
  the package. No optimisation, target, linker or plugin flags, no response
  files, no scripts, no configure step. A library that needs a configure step
  gets its generated `config.h` committed and pinned.
- Prebuilt `archives` (ELF or pinned bitcode) are allowed per target with
  their SHA-256 for inputs that have no source. They are flagged in
  `module.native.json` so an audit can list them.
- D6 (`docs/design-tooling`) proposes a lockfile and E802 for hash mismatch.
  When D6 lands, the lockfile records the package directory hash and E323
  narrows to manifest errors. The registry update in section 5 notes this.

### 3.3 Build integration

- Importing a module from a package directory makes the build compile that
  package's listed sources with the **same Clang** it uses for generated C,
  with the guest's floating-point and hardening flags, to objects in the
  content-addressed `.native-cache` (key: source hash, header hashes, flags,
  compiler identity). This reuses the staging, hashing and
  `module.native.json` evidence that `--foreign-object` has today.
- With `--release --native-lto thin|full` the objects are bitcode and the pin
  of section 1.8 holds by construction. Otherwise they are ELF.
- Only imported packages are built, and only their listed sources. Link order
  is import order, then manifest order.
- Reproducible and offline: no network, no clock (`-Wdate-time -Werror`), no
  absolute paths in objects (`-ffile-prefix-map`, already used for debug
  info), no environment beyond what `module.native.json` records. Exit test:
  two builds in different directories give byte-identical `program` files.
- A package may import `base:` and other `vendor:` packages. `base:` and
  `core:` never import `vendor:`.

### 3.4 Wrapping unsafe C behind a safe, qualified API

```uni
// vendor/zlib/zlib.crk  (illustrative syntax)
import "base:c"
import "vendor:zlib/raw"

// Owner of one inflate state. One word: the C pointer. Cleanup calls inflateEnd.
pub type Inflater { state: c.MutPtr(raw.z_stream) }

// The allocator is an argument. zlib's zalloc/zfree are routed to it through
// callbacks; nothing is taken from malloc behind the caller's back.
export fn inflater_in(arena: mut Arena) -> Error!Inflater {
    unsafe {
        let state = try c.non_null(raw.crank_inflate_new(c.function_of(allocate_from_arena),
                                                         c.pointer_of_arena(mut arena)))
        return Inflater { state: state }
    }
}

// Caller owns both buffers. Returns bytes produced. No allocation, no copy
// beyond what inflate itself writes into output.
export fn inflate_into(inflater: mut Inflater, input: []u8, output: mut []u8) -> Error!usize {
    unsafe {
        let produced = raw.crank_inflate(inflater.state, input, output)
        if produced < 0 { fail from_status(produced as i32) }
        return produced as usize
    }
}
```

Used as `let n = try zlib.inflate_into(mut inflater, packed, mut out)`: qualified,
`try` at the line, allocator visible at construction.

Rules for a vendor module:

1. `unsafe`, `extern` and `base:c` types stay inside the package. No exported
   signature mentions a pointer (E214). The safe surface is slices, C-layout
   value records, owner records and `E!T`.
2. Every function that can make the C side allocate takes an allocator or an
   arena argument, or writes into caller storage. A library with a fixed
   internal `malloc` is wrapped only with that fact in the function name
   (`open_with_c_heap`) and its memory counted against `--memory-limit` by
   the D5 provider descriptor (`take` / `give ... in A`).
3. Every C status becomes an error enum value at the call line (section 1.6).
4. Small C shims (`crank_inflate` above: set `next_in`, call `inflate`,
   return produced or negative status) are allowed in `c/`, pinned like any
   source. Under bitcode LTO they inline away; they keep struct poking in C,
   where the header is authoritative.
5. Outside `vendor:` and `base:`, `unsafe` stays legal (application code may
   bind its own C), and D6's E805 reports undeclared `unsafe` in a dependency.

### 3.5 Conformance tier

A program that imports a vendor C package runs on native only until slice W3.
The differential suite marks such programs `native-only` (as
`examples/native-c-interop` is kept out of four-engine discovery today), and
the standing rule "every slice lands on all four backends" applies to the
rejection path: the other three engines must reject with E212 before output.

## 4. Slice plan with measurable exits

Each slice is one PR to `dev`. "Row" means a new variant in
`tools/interop_call_overhead.py`, reported as instructions per iteration by
the same slope method. Every slice also keeps `python3 tools/bench/bench_changed.py --base origin/dev --candidate HEAD --samples 1 --max-count-increase 1`
green: programs that do not use the feature change no count.

| # | Slice | Exit (measured) | Codes |
| --- | --- | --- | --- |
| C0 | Overhead harness (this branch) | table of section 0.1 reproduces; `extern` = 12.00, `guest` = 1.24 on Clang 22.1.8 x86-64 | - |
| C1 | Pinned bitcode foreign inputs under `--native-lto` | new supported row `extern-bitcode` within 1% of `guest`; mismatched producer rejected before link | E322 |
| C2 | C-layout records by value and `[]T` (D5 slices 1-2) | row `record-by-value` (two-`f64` record): equal to the same call from a C caller, ELF and bitcode | E213 |
| C3 | `base:c` pointers, typed opaque handles, nullable forms (D5 slice 3) | row `non-null`: `try c.non_null` adds at most 2 instructions per call over the C `if (!p)` version (expected 0) | E214, E218 |
| C4 | Callbacks with depth counter (D5 slice 4) | row `callback` (C loop calling a Crank comparator): at most 4 over a C comparator on ELF, equal under bitcode; reentry tests trap | E215 |
| C5 | `c.errno`, `c.terminated_in`, status wrappers; `take`/`give` (D5 slice 5) | row `status-wrapper`: success path equal to C `if (n < 0)` caller; failure path allocates nothing (`live_allocations()` = 0) | E216, E219 |
| C6 | `crank bindgen` with provenance and `--check` (D5 slice 6) | golden output for three headers; `--check` fails on a one-byte header change; no build invokes it | E324 |
| V1 | Vendor manifest, `crank vendor verify`, source builds into the native cache | two builds in different directories: byte-identical `program`; build with network disabled succeeds; tampered source rejected | E323 |
| V2 | First package: `vendor:zlib` inflate with arena allocator | inflate of a fixed corpus within 1% instructions of a C driver linked to the same objects under LTO; zero `malloc` calls (checked by linking a `malloc` that traps) | - |
| W1 | `extern "wasm"` user imports on both Wasm backends | `tools/profiling/wasm_instruction_profile.py` row: import call adds at most 2 instructions (marker) over a raw `call`; Clang Wasm and Direct Wasm outputs agree | E320, E321 |
| W2 | WASI 0.1 host adapter for `core:io` / `core:fs`, all four engines | word-count on Wasmtime: zero guest-side byte copies between read buffer and tokenizer (copy-byte counter of the count gate unchanged from the in-memory variant) | - |
| W3 | C packages on Clang Wasm through `wasm-ld`; 0.2 component by adapter | `vendor:zlib` differential native vs Clang Wasm; component validates with `wasm-tools validate` | E212 narrowed |
| W4 | Native canonical ABI (D5 slices 7-9) | copies per crossing equal the table in section 2.4: one per string or list, none for scalars and handles | E217 |

Order: C0, C1 (largest measured win, smallest surface), C2, C3, V1, C5, V2,
C4, C6, then W1-W4. W1-W2 depend only on D3's host adapter and can run in
parallel with the C track. All exits above except C0 are targets, not
measurements.

## 5. Diagnostic codes

The registry (`docs/design/design-order.md` section 3 on `docs/design-order`) gives
D5 the range E210-E219 with E210-E212 in the tree and E213-E217 assigned.
E218 and E219 are the last two free codes of that range. This design needs
five more, and takes the block **E320-E329 "interop: Wasm imports, foreign
inputs, vendor packages"**. E300-E309 is concurrency (D4) and E310-E319 is
typed errors (`docs/typed-errors-design`), so E320 is the first free block.

| Code | Meaning | Status |
| --- | --- | --- |
| E210-E212 | foreign type not admitted; call outside `unsafe`; native-only feature | in tree |
| E213 | invalid C layout | D5, kept |
| E214 | raw pointer outside `unsafe` or in a safe signature | D5, kept |
| E215 | invalid callback | D5, kept |
| E216 | `take` / `give` contract violation | D5, kept |
| E217 | WIT construct with no mapping | D5, kept |
| E218 | nullable pointer used where a non-null pointer is required | new, in range |
| E219 | `c.errno()` not directly after the foreign call it reports on | new, in range |
| E320 | malformed or duplicate `extern "wasm"` import | new block |
| E321 | user Wasm import on an engine that cannot supply it | new block |
| E322 | foreign bitcode does not match the pinned compiler, target or data layout, or is supplied without `--native-lto` | new block |
| E323 | vendor manifest invalid, or a listed input is missing, unlisted or has the wrong hash | new block; narrows when D6's E802 lands |
| E324 | generated bindings do not match their recorded header, compiler or flags (`bindgen --check`) | new block |
| E325-E329 | reserved | - |

D6's E801-E805 are used as assigned and not redefined.

## 6. How this meets the owner decisions

- **One failure rule.** Null (`try c.non_null`), status (`fail` at the call
  line, caller writes `try`), terminator copy (`try c.terminated_in`) and
  allocation are each a `try` where they can fail. No foreign status is kept
  for a later check.
- **One memory bound.** Foreign allocation routed through an explicit arena or
  a provider descriptor counts against `--memory-limit` on every backend;
  `cabi_realloc` allocates from a named arena under the same bound.
  `--wasm-memory-pages` remains an alias. A library's private `malloc` is
  outside the bound and the wrapper's name says so.
- **Qualified calls.** `c.read(p)`, `zlib.inflate_into(...)`; no
  `value.method()`.
- **Collections.** `base:c` is freestanding and has no OS dependency;
  WASI lives in `core:`'s host adapter; C wrappers live in `vendor:`. No
  existing `core/*.crk` file moves. No implicit allocator context anywhere,
  including callbacks.

## 7. Changes to D5 (appendix A)

| D5 | Here | Why |
| --- | --- | --- |
| bare intrinsics `ptr_read`, `c_fn`, `CFn` | `base:c` module: `c.read`, `c.function_of`, `c.Fn` | qualified calls and collections (owner decision) |
| all pointers nullable, `ptr_is_null` | nullability in the type, `try c.non_null`, E218 | one failure rule; same machine word |
| one `Opaque` | body-less `extern "C" type` per handle type, plus `c.Opaque` | distinct handle types at no cost |
| bitcode rejected | pinned bitcode under `--native-lto`, E322 | measured: the whole call gap (section 0.1) |
| WASI 0.2 directly | 0.1 first, 0.2 by adapter, canonical ABI last | zero guest copies, no new tooling |
| header tool output checked in | same, plus provenance and `--check`, E324 | pinned under `vendor:` |
| no package story | section 3 | goal of this phase |

## 8. Decisions (accepted 2026-12-10)

D5-1 to D5-3 were decided on D5 (docs/design/design-order.md section 5) and are kept.
D5-4 to D5-8 are this design's open questions; the coordinator accepted every
recommendation.

| # | Question | Decision |
| --- | --- | --- |
| D5-1 | Admit `bool` fields or force `u8` | Admit with the checked load (`_Bool` is the C ABI type); authors who want no check write `u8` |
| D5-2 | Native WASI: own shim or a linked WASI host | Shim, and it is the D3 host adapter, not a second one; Wasmtime in CI is the conformance reference |
| D5-3 | Unions and bitfields | Excluded; binding generation reports them as skipped |
| D5-4 | Body-less `extern "C" type` versus D5's single `Opaque` | Typed handles: no run-time cost, and generated bindings stay type-distinct; `c.Opaque` stays for untyped `void *` |
| D5-5 | Prebuilt bitcode archives | Sources only in V1 and V2; prebuilt bitcode is added when a real closed input needs it. E322 is specified either way |
| D5-6 | Reentry marker on non-LTO calls (2 of 12 instructions) | Kept unconditionally: LTO removes it when provably dead, and a "does not reenter" annotation would be an unchecked promise |
| D5-7 | Manifest format | JSON (section 3.2) until D6 fixes a project configuration format, then `package.json` folds into it |
| D5-8 | WASI 0.1 first | Yes: 0.1 (preview 1) first, 0.2 by adapter, native canonical ABI last (section 2.3). Revisit only if D3's host adapter is specified against 0.2 interfaces before W2 starts |

## Appendix A. D5 as written (superseded, kept for reference)

The earlier D5 design, merged from `docs/design-interop` (1b1ae1e) without
edits except heading levels. Where it disagrees with sections 0-8 above,
those sections govern; section 7 lists every such change. Kept from D5
unchanged: the two-layer split (C layer native only, component layer on all
four backends), `extern "C" type` records and their layout rules (A.1),
lexical `unsafe` for raw pointers with no borrow origin (A.2), C-callable
Crank functions with the depth counter (A.3), `take` / `give ... in A`
over provider descriptors (A.4), the optional header tool (A.5), the WIT type
mapping and resource handles as affine owners (A.6), the per-backend lowering
table, the test plan and codes E213-E217.

Status: design only, 2026-12-10. Nothing here is implemented. It extends the
closed scalar/byte-slice C boundary in [docs/reference/c-interop.md](../reference/c-interop.md), the
provider descriptors in [docs/reference/native-provider-runtime.md](../reference/native-provider-runtime.md)
and the private `env` contract in [HOST-ABI.md](../../HOST-ABI.md), and it is
ROADMAP phase 5 ("Interop: WASI, Component Model").

### Summary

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

### Where it attaches today

- Parsing: `extern "C" fn ...;` and `extern "C" allocator` in the declaration
  parser of `crank_lang/frontend/frontend.py`; `unsafe { }` is parsed as an `unsafe` node (`crank_lang/frontend/frontend.py` ~674).
- Checking: `validate_foreign_declaration` (closed scalar set `FOREIGN_SCALARS` plus
  `[]u8`/`mut []u8`, E210); the checker's `unsafe_depth` counter and the E211 check
  in the checker's `call` method (`crank_lang/frontend/frontend.py` ~1832); `native_only_feature_token` / `reject_foreign_features` (E212),
  called by `crank_lang/backends/direct_wasm/direct_wasm.py` and the Clang Wasm path; `lower_with_native_evidence`
  in `crank_lang/ir/ir.py` caches that walk.
- Native lowering: `crank_lang/backends/c/backend.py` call lowering captures every foreign operand
  (`plan_call` steps, `StepKind.CAPTURE_VALUE`), expands slices to pointer + length,
  brackets the call with `uni_foreign_active`, and public entries trap while it is
  set; `foreign_header` / `foreign_parameter_types` write `module.imports.h`.
- Linking: `crank_lang/backends/c/native_build.py` `foreign_object_inputs`, `stage_foreign_objects`,
  `verify_foreign_inputs` (hashed, staged ELF objects and archives).
- Layout: `crank_lang/backends/shared/backend_layouts.py` already has `Struct`, `Array`, symbolic `Pointer`,
  `calculate_layout` and the `WASM32` / `NATIVE64` targets, but documents itself as
  internal storage layout, not a public ABI.
- Wasm imports: `crank_lang/backends/shared/wasm_binary.py` `import_function`, `crank_lang/backends/direct_wasm/direct_wasm_io.py`
  `install_io_imports`, `crank_lang/backends/direct_wasm/wasm_abi.py` `signature` (hidden context pointer last).
- Effects: `crank_lang/semantics/native_callback_effects.py` is a may-effect analysis for provider
  callbacks; foreign calls are "unknown effects" and block the freestanding profile.

### A.1 C structs: `extern "C" type`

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

### A.2 Raw pointers only under lexical unsafe

Types use the existing `identifier "(" type ")"` grammar, so no parser change:
`Ptr(T)` (read-only) and `MutPtr(T)`, with `T` an admitted C type or `Opaque`
(C `void`). Pointers are nullable, copyable, carry no borrow origin and own nothing.

```uni
extern "C" fn ctx_new() -> MutPtr(Opaque);
extern "C" fn ctx_feed(c: MutPtr(Opaque), data: []u8) -> i32;

error FeedError { NoContext = "ctx_new failed" }

fn checksum(data: []u8) -> FeedError!u32 {
    unsafe {
        let c = ctx_new()
        if ptr_is_null(c) { fail FeedError.NoContext }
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
  (a new origin kind in `crank_lang/semantics/origins.py`), so it cannot escape the block, be stored in
  an owner, or outlive it. That is conservative: valid longer lifetimes need a
  copy (`clone`), which is explicit.
- Bounds of a raw-derived slice are the given length; ordinary indexing checks
  still run. Pointer arithmetic is unchecked (unsafe author's contract).

Diagnostics: **E214** raw pointer outside unsafe (operation, or `Ptr` in a safe
signature, an owner field, a context or a `Buffer` element).

### A.3 Callbacks: C-callable Crank functions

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
  comptime parameters or an `E!T` result: a C caller cannot see a Crank error, so the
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
- Effects: callbacks are roots in `crank_lang/semantics/native_callback_effects.py` (unknown caller), and a
  foreign call that receives a `CFn` inherits the callback's effects in
  `crank_lang/semantics/function_effects.py`, so allocation evidence stays sound.

Diagnostics: **E215** invalid callback (body with `using`/`E!T`/generic parameters,
`c_fn` of a non-callback function, `CFn` signature mismatch).

### A.4 Ownership transfer contracts

Ownership crosses only with a named allocator, reusing `extern "C" allocator`
descriptors (`uni_allocator_provider_v1`) so the party that frees uses the same
allocator that allocated. Default stays borrow-for-the-call.

```uni
extern "C" allocator zlib_heap;
extern "C" fn deflate_into(src: []u8, out: take Buffer(u8) in zlib_heap) -> i32;
extern "C" fn read_blob(path: []u8) -> c.Error!give Buffer(u8) in zlib_heap;
```

- `take T in A` (Crank -> C): the argument must be an owner allocated by `A`
  (checked through the allocation-domain machinery of
  [docs/design/allocation-domains-design.md](allocation-domains-design.md)); it is moved, like any
  ownership transfer, and C receives `(T *data, size_t len, size_t cap)`.
- `give T in A` (C -> Crank result): C returns the triple; the guest checks
  `len <= cap`, non-null when `cap > 0` and alignment, then adopts it as an owner
  whose drop releases through `A`. `E!give` maps a C status out-parameter to an
  error enum value (null or negative status fails).
- Admitted `T`: `Buffer(E)` where `E` is an admitted C element. Nested owners do
  not cross; a `Text` crosses as `Buffer(u8)` plus UTF-8 validation on `give`.
- The prototypes in `module.imports.h` carry the contract as comments and as
  a struct `uni_owned_<elem>` triple, so C authors see who frees.

Diagnostics: **E216** ownership contract violation (allocator mismatch, borrowed
or nested owner passed to `take`, `give` of a non-admitted type).

### A.5 Header ingestion (optional tool)

`./crank bindgen header.h --match 'png_*' -o png.crk` runs
`clang -Xclang -ast-dump=json -fsyntax-only` and writes reviewable Crank source:
`extern "C" type`s, `extern "C" fn` declarations, `Opaque` for incomplete types,
and a comment per skipped declaration with the reason (variadic, bitfield,
union, `long double`, macro constant). It never runs implicitly during a build;
the generated file is checked in (explicit, like Zig's `translate-c` output
reviewed by hand and unlike `@cImport`). The `--foreign-header` probe of
section 1 keeps generated layouts honest when the header changes.

### A.6 WASI 0.2 (preview 2) and the Component Model

Standard: the Component Model canonical ABI and WIT, WASI 0.2.x worlds. The
first world is `wasi:cli/command` (stdin, stdout, stderr, exit, environment),
then `wasi:filesystem` and `wasi:clocks`. WASI 0.3 async waits for phase 4.
E210-E219 is the interop range in the diagnostic registry of
docs/design/design-order.md (branch `docs/design-order`).

Type mapping (WIT <-> Crank):

| WIT | Crank |
| --- | --- |
| `bool`, `u8..u64`, `s32`, `s64`, `f32`, `f64` | same scalars (`s*` = `i*`) |
| `string` | `Text` (owned) / `[]u8` validated UTF-8 borrow on params |
| `list<T>` | `Buffer(T)` result, `[]T` param |
| `record` | `type` (field names kebab-case <-> snake_case) |
| `variant` / `enum` / `option<T>` | `enum` with payloads / without / a generated two-variant generic enum (Crank has no `Option` today) |
| `result<T, E>` | `E!T` when E is an enum, with an error enum of the same names; otherwise an explicit `Result(T, E)` enum |
| `own<R>` | affine owner of a resource type, dropped by `[resource-drop]` |
| `borrow<R>` | borrowed parameter of that owner (existing loan rules) |

Resources and capabilities. WIT-ingested interfaces become Crank modules with a
`context`. A resource handle can only be produced by a function that requires
that context, so authority is visible in signatures:

```uni
import "wasi:filesystem/types@0.2.3" as fs      // generated by crank wit-bindgen

fn count_lines(dir: fs.Descriptor, name: Text) -> fs.Error!u64 using fs.Fs {
    let file = try fs.open_at(dir, name, fs.READ)   // own<descriptor>, dropped at scope end
    let bytes = try fs.read_all(file)
    return count(bytes, '
' as u8)
}
```

`IO` (today an empty marker, ROADMAP phase 2) becomes the private-field
context of SPEC.md "Host capability tokens" (`with IO = stdio(host)`); its streams
are the `wasi:cli` stdin and stdout resources. `Host` tokens and WIT
resources are one mechanism. Core modules keep the `wasi_snapshot_preview1`
lowering of today until slice 8 here adds the WASI 0.2
component build; library and user code do not change at that point.
Resource owners obey ownership exactly like `Buffer`: no copy, move on
transfer, drop calls the destructor import. Handles are i32 indices into the
host table; they are not forgeable from safe code because no conversion from an
integer exists.

[`crank run-wasi-filter`](../guides/wasi-held-streams.md) uses the borrowed
input and output adapters below to execute import-free Crank transforms.
The host supplies standard streams only with the two explicit grants.

The private [pollable encoder](../../crank_lang/backends/shared/wasm_pollable_component.py)
wraps a core binary in either of two WASI 0.2.3 components. The consumer
accepts one owned pollable, borrows it for `ready` and drops it. The
clock adapter imports `subscribe-duration` and the blocking method. The
clock and poll interfaces share the same resource type through a type alias.
[Wasmtime tests](../../tests/test_wasi_resource_import.py) compare these
adapters with WAT fixtures, run the real timer and check stale handles,
double drops and undeclared imports. The adapters accept trusted probe
guests and rely on engine validation before linking. Production
`--component` builds still reject core imports.

The private [stdin adapter](../../crank_lang/backends/shared/wasm_input_component.py)
encodes a single-byte probe, a bounded chunk reader and a fill operation.
They request stdin, a monotonic timer, streams, errors and polling. Each poll
borrows both subscriptions. Each call checks readiness before reading and
drops both subscription owners before closing the stream. Linux pipe tests compare
the binary and WAT single-byte paths for readiness, deadlines, bytes and EOF.

The chunk reader accepts a limit from 1 through 4096 bytes and performs one
read. It returns a possibly short byte list or a named error for an expired
deadline, closed stream, empty read, host failure or invalid limit. Invalid
limits fail before opening stdin. The poll indices and byte list use the
same scratch area at different times. Calls are sequential and the canonical
lift copies each result before scratch reuse. Tests retain earlier results
through later reads, including a full 4096-byte transfer and EOF.

The fill operation uses the same limit and one monotonic timer for all reads
in a call. It polls the original subscriptions before each read of at most
256 bytes. When input and timer are both ready, the timer wins. Before the
next poll can overwrite scratch, the guest appends the bytes to a separate
4096-byte region. The caller receives a record with the accumulated bytes
and a terminal status, including partial data on timeout, EOF, an empty
read or a host failure. Wasmtime tests check real pipe reads and use a
controlled provider to observe timer creation and resource destruction.

The separate [stdout probe](../../crank_lang/backends/shared/wasm_output_component.py)
requests an output stream, two pollables and one monotonic deadline for
the transfer. It polls before each `check-write`, sends at most the granted
byte count and retries a zero grant once after polling again. It checks
readiness and credit again after `flush`. The result reports the number of
bytes accepted by successful writes even when a later operation fails or
times out. Only `complete` confirms the flush for a nonempty transfer.
The guest accepts up to 4096 bytes. Larger arguments return `invalid-length`
if they fit the 65,472-byte argument area. A larger list traps during
canonical lowering before the guest opens stdout.

Diagnostics: **E217** WIT construct with no mapping (e.g. `flags` until
implemented, `future`/`stream` before phase 4), reported by the ingestion tool and
by the checker when a hand-written interface uses it.

### Lowering per backend

| Feature | Interpreter | Native C | Clang Wasm | Direct Wasm |
| --- | --- | --- | --- | --- |
| C structs, pointers, callbacks, `take`/`give` | E212 | C struct + asserts; pointer = C pointer; callback = C function with depth check | E212 | E212 |
| Header ingestion | tool output only | probe compile | n/a | n/a |
| WIT records/variants/lists | Python values | existing layouts | canonical ABI lift/lower in emitted C | canonical ABI lift/lower in `wasm_code` |
| WASI p2 imports | Python host implementing the world (`crank_lang/interpreter/runtime.py`) | C shim to POSIX in `runtime/c/c_runtime.h` | `import_module("wasi:cli/stdout@0.2.x")` attributes | `import_function("wasi:...")` |
| Component packaging | n/a | n/a | `wasm-tools component new` on the core module plus WIT custom section | same |
| `cabi_realloc` export | n/a | n/a | wraps the module allocator | wraps `crank_lang/backends/direct_wasm/wasm_allocator.py` |

The canonical ABI copy is the only cost on Wasm: strings and lists are copied
into guest memory by the host (as today's `read` import), owned resources are
i32. The env contract of HOST-ABI.md remains the default; `--wasm-host wasi-p2`
selects the component build. Programs that do not import WIT interfaces emit
exactly today's module (no `cabi_realloc`, no extra imports).

### Interaction with the rest of the language

- **Ownership/borrowing:** borrow-for-the-call stays the default and the only
  safe-code path; `take`/`give` reuse moves and allocation domains; raw-derived
  slices get a lexical origin; WIT `own`/`borrow` map one-to-one onto owners and loans.
- **Comptime generics:** foreign declarations stay monomorphic. A generic Crank
  wrapper may call several foreign functions; `extern "C" type` may be a type
  argument of ordinary generics (it is a plain value). A new comptime intrinsic
  `size_of(T)` (C `sizeof` for admitted types) is needed by callbacks.
- **Errors:** errors never cross C (callbacks cannot return `E!T`; `E!give` maps a
  status). On components `E!T` is `result<T, enum>`.
- **Capabilities:** C calls stay unknown-effect and context-free. Component
  imports are reachable only through `using` contexts, so the WASI authority of a
  function is in its signature.

### Comparison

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

### Principles check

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
   identical instruction counts via `tools/bench/bench_changed.py`.
7. **Standards.** C11 layout and `_Static_assert` on the target ABI (SysV x86-64,
   AAPCS64); Clang's JSON AST for ingestion; WIT, the canonical ABI and WASI 0.2;
   `wasm-tools` for packaging. Departure: `result<T, E>` whose E is not an enum maps to an
   explicit `Result` enum rather than `E!T`, recorded here.
8. **Measure, record.** Each slice below lands with its benchmark under the count
   gate and its numbers in `docs/reports/`, including negative results.

### Benchmark that gates it

- `benchmarks/interop-sort` (native): 1M `Pair` records sorted with libc `qsort`
  and a Crank `by_key` callback, plus a 10M-call loop of `point_norm(Point)`. C
  baseline: the same program in C. Gate: executed instructions (perf_event_open)
  <= C + 1%, and the existing suite unchanged.
- `benchmarks/wasi-word-count` (both Wasm backends under Wasmtime, interpreter and
  native via shims): word-count over stdin through `wasi:cli`. Gate: guest
  instructions (`tools/profiling/wasm_instruction_profile.py`) <= env-contract build + copy bytes,
  counted by the existing copy-byte-weighted gate.

### Test plan

- Checker: one rejection test per new diagnostic E213-E217 and per rule bullet
  (pointer in safe signature, `slice_from_raw` escape, callback with `E!T`,
  allocator mismatch on `take`), mirroring the existing C-INTEROP tests.
- Layout: `backend_layouts` unit tests against `offsetof` from a compiled probe
  on native64; a deliberately mismatched header must fail the build.
- Native runtime: callback reentry (allowed inside a call, trap outside, trap on
  public reentry), `give` with corrupted triples traps, `take`/`give` leak checks
  under the ownership sanitizer and ASan.
- E212: every C-layer form rejected on interpreter, Clang Wasm and Direct Wasm,
  including unused declarations.
- Components: differential tests (`runtime/js/wasm-differential.mjs`, `tools/checks/conformance.py`) for
  each mapped WIT type round-trip on all four backends; Wasmtime run via
  `scripts/check_wasmtime.py` with a `wasi-p2` group; `wasm-tools validate` on the
  component; resource drop order and double-drop rejection.
- Fuzz: extend `tools/checks/fuzz_differential.py` with generated records crossing WIT.

### Implementation plan (PR-sized slices)

| # | Slice | Size |
| --- | --- | --- |
| 1 | `extern "C" type` parse/check (E213), layout via `calculate_layout`, header emission with static asserts, by-value params/results | M (~500 lines + tests) |
| 2 | `[]T`/`mut []T` foreign slices for admitted `T`; `--foreign-header` probe | S (~250) |
| 3 | `Ptr`/`MutPtr`/`Opaque`, unsafe intrinsics, lexical origin for `slice_from_raw` (E214) | M (~600) |
| 4 | Callbacks: `extern "C" fn` with body, `CFn`, `c_fn`, depth counter, effects (E215); `interop-sort` benchmark | M (~600) |
| 5 | `take`/`give ... in A` over provider descriptors (E216) | M (~450) |
| 6 | `crank bindgen` tool and its golden tests | S (~350) |
| 7 | WIT type mapping and canonical ABI lift/lower for scalars, strings, lists, records (Clang + Direct Wasm), `cabi_realloc` | L (~900) |
| 8 | `wasi:cli/command` world: interpreter and native shims, `--wasm-host wasi-p2`, component packaging, `wasi-word-count` benchmark | L (~800) |
| 9 | Resources: `own`/`borrow` as owners/loans, capability contexts, `wit-bindgen` ingestion (E217), `wasi:filesystem` subset | L (~900) |

Slices 1-6 depend only on the current native interop; 7-9 need phase 2's real
`IO` capability (ROADMAP entry criterion) and leave async to phase 4.

