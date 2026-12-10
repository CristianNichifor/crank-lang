# Interop design, phase 5: full C interop and library packages at zero overhead

Status: design plus one measurement prototype (`tools/interop_call_overhead.py`).
Nothing here changes the compiler. This document extends the D5 design
(`docs/INTEROP-DESIGN.md` on branch `docs/design-interop`, 389 lines) and keeps its
surface and codes E213-E217 where it names them. It adds what D5 leaves open:
a measured overhead target, cross-language inlining, status-to-`!T` wrappers,
user Wasm imports, the WASI 0.1 / 0.2 choice and `vendor:` packages. Section 7
lists every place where this document changes D5.

Sources carry a URL. A claim marked **(unverified)** is from memory and was
not fetched while writing; a claim marked **(fetched 2026-12-10)** was read
from the URL on that day.

## 0. Starting point and goal

Today ([C-INTEROP.md](C-INTEROP.md), [SPEC.md](../SPEC.md) "Native scalar C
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
| `c.non_null(p) -> !c.Ptr(T)` | the null test; fails with a fixed message | no |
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
`!T` result, so every fallible line in it is handled there with `catch`. A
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
closures do not cross C (DESIGN-ORDER, D5 row).

### 1.6 `errno` and status codes to `!T` in safe wrappers

No new syntax. A wrapper is ordinary code: call, test, `fail`.

```uni
// vendor/posix/file.uni  (illustrative; the collection syntax is feat/collections)
import "base:c"

extern "C" fn write(fd: i32, bytes: []u8) -> i64;   // ssize_t write(int, const void *, size_t)

export fn write_some(fd: Descriptor, bytes: []u8) -> !usize {
    unsafe {
        let written = write(fd.number, bytes)
        if written < 0 { return fail(error_name(c.errno())) }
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
- Errors are immutable static strings (SPEC "`!T` is either a T or an immutable
  UTF-8 string error"). `error_name` is a guest function returning string
  literals, so a failure allocates nothing.
- Libraries that return their status directly (zlib `Z_BUF_ERROR`, SQLite
  result codes) use the same pattern without `c.errno()`.
- The caller writes `try posix_file.write_some(fd, bytes)`. Nothing is sticky:
  the foreign status is converted at the call line and never stored for a
  later check (owner decision, evidence `perf/slab-reserve-proof` d70cb4f).
- NUL-terminated strings are the one unavoidable copy on the C side: a Crank
  slice is pointer plus length with no terminator. `c.terminated_in(mut scratch, text) -> !c.Ptr(u8)`
  copies into caller-named storage and fails when it does not fit or `text`
  contains a zero byte. Wrappers should prefer length-taking C entry points
  where the library has them.

Ownership transfer keeps D5 section 4 (`take` / `give ... in A`, E216).

### 1.7 Header-driven binding generation

Keep D5 section 5 and pin it:

- `python3 uni.py bindgen HEADER --match PATTERN -o FILE.uni` runs
  `clang -Xclang -ast-dump=json -fsyntax-only` and writes Crank declarations.
  It runs **offline and by hand**, never during a build.
- The output starts with a provenance comment: header SHA-256, every included
  project header's SHA-256, `clang --version`, target triple, the exact flags
  and the match pattern. `uni.py bindgen --check FILE.uni` regenerates and
  compares; a difference is **E314**. CI runs the check; a build does not.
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
  the Clang recorded in `module.native.json`. A mismatch is **E312**, before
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
  (**estimate**, slice W1 measures it with `wasm_instruction_profile.py`).
- Parity: an import has no meaning on the interpreter or native. A program
  with user imports builds for Wasm only; other engines reject it with
  **E311**. Malformed or duplicate declarations are **E310**. The one import
  set that all four engines implement is WASI (next section), through D3's
  host adapter (decision D5-2).
- Exports keep [HOST-ABI.md](../HOST-ABI.md). This slice adds no export form.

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
  linked by `wasm-ld`, share one linear memory; a `[]T` between them is a
  pointer and a length and is never copied. Components are deployment
  boundaries between mutually distrusting parts, chosen by the person who
  ships, not by the person who imports a library.
- Crank picks UTF-8 as its canonical string encoding, so a UTF-8 peer costs a
  copy and no transcode.
- The receiver's `cabi_realloc` is an allocation Crank did not write at the
  call line. To keep allocators explicit, an exported function that takes a
  `string` or `list` declares the arena its arguments are lowered into
  (`export "wit" fn f(text: []u8 in request_arena)`); the generated
  `cabi_realloc` allocates from that arena and traps past its bound, which is
  the same bound `--memory-limit` enforces. A WIT construct with no mapping is
  **E217**.
- To move bulk data across a component boundary without the copy, pass a
  resource handle and stream through it. That is an API choice the wrapper
  author makes visible; the ABI cannot hide it.

## 3. `vendor:` packages

`vendor:` holds audited, content-pinned wrappers of C (later Wasm) code.
There is no registry and no resolver: a package is a directory under a
collection root named on the command line or in the project configuration
(`feat/collections`), and `import "vendor:zlib"` binds `zlib`.

### 3.1 Layout

```text
vendor/zlib/
  zlib.uni            the safe API; file = module; the only exported surface
  raw.uni             uni.py bindgen output: extern declarations, records, constants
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
  "bindings": {"path": "raw.uni", "header": "c/zlib.h", "match": "inflate*|z_stream*"},
  "c_flags": ["-std=c11", "-DZ_SOLO"],
  "targets": ["x86_64-linux-gnu"]
}
```

- `origin` is a record of where the bytes came from. No tool in the build
  path opens it. A person fetches and unpacks; `uni.py vendor verify` rehashes
  every listed file and the bindings provenance (section 1.7).
- Every C source and header that the build reads is listed with its SHA-256.
  An unlisted file under `c/`, a missing file or a hash mismatch is **E313**.
- `c_flags` is a closed list: language standard, `-D`, `-U`, `-I` inside
  the package. No optimisation, target, linker or plugin flags, no response
  files, no scripts, no configure step. A library that needs a configure step
  gets its generated `config.h` committed and pinned.
- Prebuilt `archives` (ELF or pinned bitcode) are allowed per target with
  their SHA-256 for inputs that have no source. They are flagged in
  `module.native.json` so an audit can list them.
- D6 (`docs/design-tooling`) proposes a lockfile and E802 for hash mismatch.
  When D6 lands, the lockfile records the package directory hash and E313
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
// vendor/zlib/zlib.uni  (illustrative syntax)
import "base:c"
import "vendor:zlib/raw"

// Owner of one inflate state. One word: the C pointer. Drop calls inflateEnd.
export type Inflater { state: c.MutPtr(raw.z_stream) }

// The allocator is an argument. zlib's zalloc/zfree are routed to it through
// callbacks; nothing is taken from malloc behind the caller's back.
export fn inflater_in(arena: mut Arena) -> !Inflater {
    unsafe {
        let state = try c.non_null(raw.crank_inflate_new(c.function_of(allocate_from_arena),
                                                         c.pointer_of_arena(mut arena)))
        return Inflater { state: state }
    }
}

// Caller owns both buffers. Returns bytes produced. No allocation, no copy
// beyond what inflate itself writes into output.
export fn inflate_into(inflater: mut Inflater, input: []u8, output: mut []u8) -> !usize {
    unsafe {
        let produced = raw.crank_inflate(inflater.state, input, output)
        if produced < 0 { return fail(status_name(produced as i32)) }
        return produced as usize
    }
}
```

Used as `let n = try zlib.inflate_into(mut inflater, packed, mut out)`: qualified,
`try` at the line, allocator visible at construction.

Rules for a vendor module:

1. `unsafe`, `extern` and `base:c` types stay inside the package. No exported
   signature mentions a pointer (E214). The safe surface is slices, C-layout
   value records, owner records and `!T`.
2. Every function that can make the C side allocate takes an allocator or an
   arena argument, or writes into caller storage. A library with a fixed
   internal `malloc` is wrapped only with that fact in the function name
   (`open_with_c_heap`) and its memory counted against `--memory-limit` by
   the D5 provider descriptor (`take` / `give ... in A`).
3. Every C status becomes `!T` at the call line (section 1.6).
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
the same slope method. Every slice also keeps `python3 bench_changed.py --base origin/dev --candidate HEAD --samples 1 --max-count-increase 1`
green: programs that do not use the feature change no count.

| # | Slice | Exit (measured) | Codes |
| --- | --- | --- | --- |
| C0 | Overhead harness (this branch) | table of section 0.1 reproduces; `extern` = 12.00, `guest` = 1.24 on Clang 22.1.8 x86-64 | - |
| C1 | Pinned bitcode foreign inputs under `--native-lto` | new supported row `extern-bitcode` within 1% of `guest`; mismatched producer rejected before link | E312 |
| C2 | C-layout records by value and `[]T` (D5 slices 1-2) | row `record-by-value` (two-`f64` record): equal to the same call from a C caller, ELF and bitcode | E213 |
| C3 | `base:c` pointers, typed opaque handles, nullable forms (D5 slice 3) | row `non-null`: `try c.non_null` adds at most 2 instructions per call over the C `if (!p)` version (expected 0) | E214, E218 |
| C4 | Callbacks with depth counter (D5 slice 4) | row `callback` (C loop calling a Crank comparator): at most 4 over a C comparator on ELF, equal under bitcode; reentry tests trap | E215 |
| C5 | `c.errno`, `c.terminated_in`, status wrappers; `take`/`give` (D5 slice 5) | row `status-wrapper`: success path equal to C `if (n < 0)` caller; failure path allocates nothing (`live_allocations()` = 0) | E216, E219 |
| C6 | `uni.py bindgen` with provenance and `--check` (D5 slice 6) | golden output for three headers; `--check` fails on a one-byte header change; no build invokes it | E314 |
| V1 | Vendor manifest, `uni.py vendor verify`, source builds into the native cache | two builds in different directories: byte-identical `program`; build with network disabled succeeds; tampered source rejected | E313 |
| V2 | First package: `vendor:zlib` inflate with arena allocator | inflate of a fixed corpus within 1% instructions of a C driver linked to the same objects under LTO; zero `malloc` calls (checked by linking a `malloc` that traps) | - |
| W1 | `extern "wasm"` user imports on both Wasm backends | `wasm_instruction_profile.py` row: import call adds at most 2 instructions (marker) over a raw `call`; Clang Wasm and Direct Wasm outputs agree | E310, E311 |
| W2 | WASI 0.1 host adapter for `core:io` / `core:fs`, all four engines | word-count on Wasmtime: zero guest-side byte copies between read buffer and tokenizer (copy-byte counter of the count gate unchanged from the in-memory variant) | - |
| W3 | C packages on Clang Wasm through `wasm-ld`; 0.2 component by adapter | `vendor:zlib` differential native vs Clang Wasm; component validates with `wasm-tools validate` | E212 narrowed |
| W4 | Native canonical ABI (D5 slices 7-9) | copies per crossing equal the table in section 2.4: one per string or list, none for scalars and handles | E217 |

Order: C0, C1 (largest measured win, smallest surface), C2, C3, V1, C5, V2,
C4, C6, then W1-W4. W1-W2 depend only on D3's host adapter and can run in
parallel with the C track. All exits above except C0 are targets, not
measurements.

## 5. Diagnostic codes

The registry (`docs/DESIGN-ORDER.md` section 3 on `docs/design-order`) gives
D5 the range E210-E219 with E210-E212 in the tree and E213-E217 assigned.
E218 and E219 are the last two free codes of that range. This design needs
five more, and asks the registry for a new block **E310-E319 "interop: Wasm
imports, foreign inputs, vendor packages"**; E300-E309 is the last assigned
block before E800 and E310-E319 appears nowhere in the registry.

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
| E310 | malformed or duplicate `extern "wasm"` import | new block |
| E311 | user Wasm import on an engine that cannot supply it | new block |
| E312 | foreign bitcode does not match the pinned compiler, target or data layout, or is supplied without `--native-lto` | new block |
| E313 | vendor manifest invalid, or a listed input is missing, unlisted or has the wrong hash | new block; narrows when D6's E802 lands |
| E314 | generated bindings do not match their recorded header, compiler or flags (`bindgen --check`) | new block |
| E315-E319 | reserved | - |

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
  existing `core/*.uni` file moves. No implicit allocator context anywhere,
  including callbacks.

## 7. Changes to D5 (`docs/design-interop`)

| D5 | Here | Why |
| --- | --- | --- |
| bare intrinsics `ptr_read`, `c_fn`, `CFn` | `base:c` module: `c.read`, `c.function_of`, `c.Fn` | qualified calls and collections (owner decision) |
| all pointers nullable, `ptr_is_null` | nullability in the type, `try c.non_null`, E218 | one failure rule; same machine word |
| one `Opaque` | body-less `extern "C" type` per handle type, plus `c.Opaque` | distinct handle types at no cost |
| bitcode rejected | pinned bitcode under `--native-lto`, E312 | measured: the whole call gap (section 0.1) |
| WASI 0.2 directly | 0.1 first, 0.2 by adapter, canonical ABI last | zero guest copies, no new tooling |
| header tool output checked in | same, plus provenance and `--check`, E314 | pinned under `vendor:` |
| no package story | section 3 | goal of this phase |

## 8. Open questions, each with a recommendation

1. **Body-less `extern "C" type` versus D5's single `Opaque`.** Recommend
   typed handles: no run-time cost, and generated bindings stay type-distinct.
2. **Prebuilt bitcode archives.** Recommend sources only in V1 and V2, and add
   prebuilt bitcode when a real closed input needs it; E312 is specified
   either way.
3. **Reentry marker on non-LTO calls** (2 of 12 instructions). Recommend
   keeping it unconditionally: LTO removes it when it is provably dead, and a
   "does not reenter" annotation would be an unchecked promise.
4. **Manifest format.** Recommend JSON as above until D6 fixes a project
   configuration format, then fold `package.json` into it.
5. **WASI 0.1 first.** Recommend yes; revisit if D3's host adapter is
   specified against 0.2 interfaces before W2 starts.
