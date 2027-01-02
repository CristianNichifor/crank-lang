# Native C imports and borrowed byte slices

The native backend supports explicit C function imports with scalars, borrowed
slices, pointers, C records and callbacks. This page covers scalars, slices and
build inputs; SPEC.md "base:c types, pointers and callbacks" covers the rest. This is an unsafe boundary into trusted native
code. It does not provide a sandbox or extend the language's memory-safety
guarantees to C.

## Build the example

Run these commands from the repository root with Clang on Linux or on an
arm64 or x86_64 Mac.

```sh
mkdir -p outputs/native-c-interop-inputs
clang -std=c11 -fPIC -c examples/native-c-interop/scalar.c \
  -o outputs/native-c-interop-inputs/scalar.o
./crank build examples/native-c-interop/main.crk --target native \
  --foreign-object outputs/native-c-interop-inputs/scalar.o \
  -o outputs/native-c-interop
./outputs/native-c-interop/program
```

The program prints `42` and exits with status zero. The nested example directory
keeps this native-only program outside the ordinary four-engine example discovery.
The build also emits the usual native shared library by default; use
`--native-artifact exe`, `shared`, or `both` to select products explicitly.

For borrowed byte buffers, the example uses an ordinary static archive:

```sh
mkdir -p outputs/native-c-buffers-inputs
clang -std=c11 -fPIC -c examples/native-c-buffers/bytes.c \
  -o outputs/native-c-buffers-inputs/bytes.o
ar rcs outputs/native-c-buffers-inputs/libbytes.a \
  outputs/native-c-buffers-inputs/bytes.o
./crank build examples/native-c-buffers/main.crk --target native \
  --foreign-object outputs/native-c-buffers-inputs/libbytes.a \
  -o outputs/native-c-buffers
./outputs/native-c-buffers/program
```

It prints `510` and `258`. The archive is passed as one ordered link input and
staged whole; its members are not extracted or reordered by the compiler. Every
nonmetadata member must be a relocatable object for the native target.
Regular GNU and BSD archives are supported; thin archives are rejected. Every
member is format-checked, including members the linker may not select. The
archive is trusted native input; constructors in selected members execute as
part of the process.

The [Zstandard example](../../examples/native-c-zstd/README.md) combines
a C adapter object with the system library `zstd`. It passes two borrowed
slices, releases each codec context on success or error and writes only
the returned byte count. The Linux native test needs the development
header and library.

## Source contract

```uni
extern "C" fn example_add(a: i32, b: i32) -> i32;

export extern "C" fn add(a: i32, b: i32) -> i32 {
    unsafe {
        return example_add(a, b)
    }
}
```

An extern declaration has no body and ends with a required semicolon. Only the
`"C"` ABI is accepted. An omitted result means `void`.

| Uni type | C prototype type |
| --- | --- |
| `i8`, `i16`, `i32`, `i64` | `int8_t`, `int16_t`, `int32_t`, `int64_t` |
| `u8`, `u16`, `u32`, `u64` | `uint8_t`, `uint16_t`, `uint32_t`, `uint64_t` |
| `usize` | `size_t` |
| `bool` | `_Bool` |
| `f32` | `float` |
| `f64` | `double` |
| `Ptr(c.Char)`, `MutPtr(c.Char)` | `const char *`, `char *` |
| `Ptr(c.Opaque)`, `MutPtr(c.Opaque)` | `const void *`, `void *` |
| `[]u8` parameter | `const uint8_t *`, followed by `size_t` length; other numbers alike |
| `mut []u8` parameter | `uint8_t *`, followed by `size_t` length; other numbers alike |
| `void` (result only) | `void` |

Slices are borrowed only for the duration of the call. The backend captures
each slice descriptor once, in left-to-right argument order, then passes its
pointer and length as adjacent C arguments. It adds no allocation, byte copy or
null terminator. A zero-length slice is valid and may have a null pointer; C
must use the length and must not retain or use the pointer after returning.
Mutable slices require writable backing and remain subject to ordinary
mutability, overlapping-access and loan checks.

References, slices of `bool`, strings, arrays by value, owners, error unions and
allocation authorities do not cross this boundary. Slice results, comptime
parameters, constraints, capabilities (`using`), variadics and function values
are unavailable; a C callback is `CFn`.

Every direct foreign call must occur lexically inside `unsafe { ... }` in its own
function. A caller's unsafe block does not authorize a callee's body. A guest
function can encapsulate an unsafe call and expose a safe wrapper, as `add` does
above; the wrapper author is responsible for making its safe interface valid for
every admitted input. The example uses saturating C addition so every pair of
i32 arguments has defined behavior. Other C functions may require explicit input
validation in their guest wrappers.

Unsafe is an unconditional lexical scope. Locals, shadowing, ownership, borrow
origins, liveness, allocation-domain checks and automatic drops follow the usual
rules. It grants no permission to move borrowed values or escape local storage.
Inner defers run at the block's cleanup boundary. Return, try-error propagation,
break and continue retain normal cleanup behavior. A foreign call registered by
`defer` inside unsafe remains authorized when that scope later cleans up.
Arguments evaluate once, from left to right, before entering C. An early try
failure prevents later argument evaluation and the foreign invocation.

## Pointer and callback lifetimes

Before exposing a safe wrapper, document the following for each import,
including pointers nested in records. Header checks establish ABI agreement.
The wrapper and the linked C implementation must establish the memory contract.

1. **Identify the backing.** Record who owns it, how many elements are
   accessible and which are writable. A successful `c.non_null` checks only
   for null. A cast preserves mutability and extent. For a typed view with
   element size `size`, check `count <= available_bytes / size` from the
   current position and the address alignment against `c.align_of(T)`.
   Keep offsets within one live array, including its one-past position.
   Never access that last position. Handle empty slices before taking the
   address of a first element.
2. **Check the initialized length.** For a foreign output buffer, establish
   that C respects the supplied capacity even on failure. Validate the status
   and returned count before reading or exposing the written prefix. For
   example, if C fills three of eight slots, pass three to `c.slice_from`.
   Its index checks use the count you gave it. They cannot detect an inflated
   count or undo a foreign overrun. Views stay inside their `unsafe` block
   (E371) and expire earlier if the producer invalidates the storage.
3. **Account for aliases.** Preserve any shared or exclusive loans across
   C and callbacks. Do not write through a pointer derived from read-only
   input. Raw byte loads and stores may alias as described in SPEC. While a
   C view lives, do not modify it through a differently typed slice.
4. **Bound retention.** Never save a slice argument's pointer beyond the
   call. If C retains a separate raw pointer, keep its storage stable and
   prevent conflicting access until C has stopped using it. Arrange
   unregistration before releasing the backing on every normal and error
   exit. A retained `CFn` can run during a later foreign call on the same
   thread. The callback guard checks foreign call depth and cannot check
   the lifetime of saved data. Background access and foreign unwinding
   across Crank frames are unsupported.
5. **Pair each acquisition with its release.** For C-owned results distinguish
   borrowed storage (possibly invalidated by the next call) from ownership
   transferred under a specified C destructor. Release the latter exactly
   once after all views and registrations end. Use the producer's protocol
   for partial failure. For [native allocator providers](native-provider-runtime.md),
   `allocate` supplies disjoint, 16-byte-aligned physical blocks. The
   provider leaves them to the runtime until `release`. Typed children
   are destroyed before their block is released. Successful open requires
   one close after the last block on ordinary cleanup. Failed open cleans
   its own partial state. Provider callbacks cannot reenter the instance.
   Traps have no cleanup guarantee.

Two native wrappers illustrate how the release obligation depends on what C retains.

| Wrapper | Who releases the storage | When C may call back | Ordinary failure |
| --- | --- | --- | --- |
| [SQLite `bind_blob`](../../libraries/sqlite/api.crk#L125) | The caller keeps its input. SQLite takes a separate copy allocated with `sqlite3_malloc`. | SQLite calls `sqlite_release_blob` on the same thread to free the copy during replacement, clearing or finalization. | If binding fails, SQLite still releases the copy. The wrapper must never free it again. |
| [`registered` test wrapper](../../tests/native-c-interop/cleanup.crk#L55) | Crank owns the local array. [C](../../tests/native-c-interop/cleanup.c#L28) borrows one byte and stores the callback. | `apply_byte` calls `increment` synchronously while the registration is live. | On return or a propagated error, `defer unregister_byte()` clears both pointers before the array leaves scope. |

## Visiting packets during one C call

The [native packet report](../../examples/native-c-packets/main.crk) accepts
the same binary input and produces the same output as the
[portable program](../../examples/packet-report.crk). Use it when a C
library already walks the input and the caller wants a Crank calculation
for each record.

```sh
mkdir -p outputs/native-c-packets-inputs
clang -std=c11 -fPIC -c examples/native-c-packets/frames.c \
  -o outputs/native-c-packets-inputs/frames.o
./crank build examples/native-c-packets/main.crk --target native \
  --foreign-object outputs/native-c-packets-inputs/frames.o \
  -o outputs/native-c-packets
printf '\001\000\000\001\003\002\000\000\377\004' | ./outputs/native-c-packets/program
```

This prints `frames 2 bytes 2 tags 1 0 1 digest 30396`.

Crank uses one 65,539-byte input buffer, enough for a tag, a two-byte
length, the maximum 65,535-byte payload and a checksum. The report lives
across reads. Its pointer and the frame view only cross the language
boundary for one call at a time.

1. After each read Crank lends the filled prefix and the address of the
   report to [`visit_frames`](../../examples/native-c-packets/frames.c).
   C forwards the opaque context to each callback on the calling thread.
   It retains neither pointer nor the callback when it returns.
2. C checks the tag and remaining byte count before invoking `count_frame`.
   Crank borrows the complete frame with `c.slice_from` inside the callback
   and updates the report only after the checksum passes. Each callback
   uses the existing payload and allocates nothing.
3. C returns a `Progress` record by value. Its byte count excludes any
   incomplete frame. Crank checks the count before moving the unfinished
   suffix to the front of the buffer. The next call resumes at that frame.
   Asking for more data with a full buffer and no progress is an error.
4. A checksum failure stops C immediately. Only after C returns does
   `summarize` translate the status into a Crank error. At EOF any
   remaining bytes mean truncation. No partial report is printed.

## Keeping a parent open until a child closes

The [archive writer](../../tests/native-c-interop/handles/writer.crk) wraps a
[C library](../../tests/native-c-interop/handles/archive.c) whose entries must
close before their archive. The [caller](../../tests/native-c-interop/handles/main.crk)
needs no raw pointers.

```crk
fn save(key: i32, value: i32) -> WriteError!void {
    let archive = try create()
    mut entry = try begin(archive, key)
    try write(mut entry, value)
    try finish(move entry)
}
```

Give each owner a private pointer and implement `cleanup.Cleanup`. The
caller then has to move the owner to hand it off. A pointer alone cannot
tell Crank that an entry still needs the archive. Keep a private
`owner: ref Archive` in `Entry` and initialize it with `ref owner` in
`begin`. This keeps the archive alive through entry cleanup even though
the caller last names it on the second line of the function body.
The [SQLite statement](../../libraries/sqlite/api.crk) uses the same pattern.

Choose a close policy from the C contract. Here `entry_end` consumes the
entry even when a flush fails. Keep a nullable pointer in the entry.
`finish(move entry)` saves the non-null pointer and clears the field with
`c.null(entry_t)` before calling C. It can now return a flush error without
triggering a second close. If writing fails first, cleanup still sees a
live pointer and closes it once. Cleanup cannot report a second error,
so the caller receives the write error. If C leaves a handle live on a
failed close, clearing its field before the call would lose that handle.

Run the native example with Clang available using
`python3 -m unittest tests.test_native_c_interop.NativeScalarCTests.test_child_closes_once_before_parent_even_on_failed_flush`.
The example checks both success and each failure path in debug and optimized builds.

## Calling Crank from C and other languages

`export extern "C" fn` with a body is the opposite direction. No shim is needed:

```uni
export extern "C" fn checksum(data: []u8) -> u32 {
    mut low: u32 = 1
    mut high: u32 = 0
    for byte in data {
        low = (low + (byte as u32)) % 65521
        high = (high + low) % 65521
    }
    return high * 65536 + low
}
```

```sh
./crank build checksum.crk --target native --release -o out
cc main.c -Iout out/module.so -Wl,-rpath,"$PWD/out" -o main
```

`out/module.h` has `uint32_t checksum(const uint8_t *data, size_t data_len);`.
`out/module.hpp` wraps it for C++23 with `std::span` and `std::expected`.
`out/module_ctypes.py` wraps it for Python through `ctypes`: a slice takes `bytes` or a
`bytearray`, and a failed call raises the class of its error enum (see the guide
[Calling Crank](../guides/calling-crank.md)). For a read-only byte slice,
`bytes`, `bytearray` and contiguous memory views copy directly into a
temporary array. Strided views
are gathered first. Mutable byte slices require a writable contiguous
buffer and update it in place. Bindings without slice parameters omit
the conversion helpers.

With
`--target wasm --component` the same exports become a WebAssembly component:
`module.wit` states the world and `module.component.wasm` holds it (SPEC.md,
"Component exports"; **E217** for what WIT cannot state).
`out/module.c` also compiles with Clang or GCC inside another build. To replace a
C function, pass its old header with `--foreign-header`: the build fails when the
new definition differs. `tests/test_c_exports.py` calls this library from C, C++,
Rust, Zig, Go and Python. The rules are in SPEC.md, "C exports".

A function that can fail returns an error enum. C gets a code and a message:

```uni
error ParseError { Empty, BadDigit = "not a decimal digit" }

export extern "C" fn parse(text: []u8) -> ParseError!u32 { ... }
```

```c
uint32_t value;
int32_t code = parse(data, length, &value);
if (code == text_ParseError_Empty) return 0;
if (code) fprintf(stderr, "%s\n", text_ParseError_message(code));
```

The file is `text.crk`: the C names of its error enums start with `text_`, so a
program can use two libraries that each have a `ParseError`. Two libraries in one
program need different names. When a root file has a common name such as `lib.crk`,
give the library its own: `crank build lib.crk --library-name text ...`.

Any number of threads may call the exports at once, in `module.so` and in a program
that compiles `module.c`: the runtime claims arena slots atomically, counts with
atomics and keeps the error of a call per thread. Memory that one call can write must
not be passed to another call that runs at the same time. An executable built alone
(`--native-artifact exe`) with no C code linked in keeps the plain runtime, so do not
take its `module.c` for a library.

Persistent task workers need their code until process exit. On ELF, a
`--threads` build keeps `module.so` loaded after `dlclose`. Link a shared
library of your own from that `module.c` with `-Wl,-z,nodelete`. On Windows,
the first parallel group that starts the pool pins its module for the rest
of the process, even after `FreeLibrary` or if worker creation fails. If the
loader cannot pin the module, the caller runs the tasks. A host that needs
to unload a DLL should use a build without persistent workers.

A symbol that the C library also has, such as `write` or `index`, is refused
(E325): the runtime and the host program would call the Crank function instead.

## Names and module visibility

The declaration spelling is the exact C linker symbol, preserved when Uni modules
rename their internal function identities. Selective imports and normal module
privacy apply. `export extern "C" fn ...;` makes the declaration visible to Uni
importers; without a body it creates no C symbol.

Declarations of the same C symbol across modules may share an identical
signature, including whether each byte-slice parameter is read-only or mutable;
their native prototypes are coalesced. Conflicting signatures are rejected.
Reserved C identifiers, `main`, and generated `uni_`, `UNI_`, and
`u_function_` names are rejected. The generated `module.imports.h` records the C
prototypes; `module.h` declares the C exports.

The unsafe author must ensure the linked definition actually matches its declared
prototype, calling convention and behavioral preconditions. Object format and
symbol-name agreement cannot establish that contract. Wrong prototypes or C
undefined behavior can corrupt the whole process. Missing definitions fail at
link time.

## Pinned LLVM bitcode inputs

`--foreign-bitcode PATH` (Python API: `foreign_bitcode=`) links a trusted
LLVM bitcode module (`.bc`, for example `clang -O3 -flto=thin -c kernel.c -o
kernel.bc`) so the link-time optimiser can inline across the `extern "C"`
boundary. It satisfies the explicit native opt-in like `--foreign-object`, is
hashed, staged and verified the same way, and changes no `unsafe` rule.
Native LTO accepts raw LLVM bitcode. Native macOS also accepts the version-zero
LLVM wrapper that Clang emits for Darwin. Crank checks the wrapper bounds and
padding, applies the same compiler pin to the enclosed module, and hashes and
stages the complete file.

- **E320**: bitcode needs `--target native` and `--native-lto thin|full`.
- **E321**: the input is not a regular `.bc` file holding a readable module.
- **E322**: the module's producer (LLVM version), target triple or data layout
  differs from what this build's Clang writes. Rebuild it with the same Clang.
- **E323**: `llvm-bcanalyzer` is not on `PATH`, so the pin cannot be checked.

All four are reported before any compile or link. `module.native.json` then
records each input under `foreign_bitcode` (path, hash, producer, triple,
layout), the pin under `bitcode_pin`, and `native_lto`; builds without
bitcode write none of these fields. Measured with
`python3 tools/interop_call_overhead.py`: the scalar extern loop costs the
same instructions per iteration as the kernel written in Crank.

## System libraries

`--link-library NAME` links a library of the system, as `-lNAME` does. With the
real header given, the build also compares every declaration with it (E213):

```sh
./crank build sum.crk --target native --link-library z \
  --foreign-header /usr/include/zlib.h -o outputs/sum
```

```crank
extern "C" fn crc32(start: u64, data: Ptr(u8), count: u32) -> u64;   // zlib.h
extern "C" fn strlen(text: Ptr(c.Char)) -> usize;                    // string.h
```

Functions of libc need `--link-library c`, so that no import goes unannounced.
`module.native.json` lists each library under `link_libraries` with its path and
SHA-256. On macOS, `--link-library c` links the active SDK's
`usr/lib/libSystem.tbd` and records the digest of that stub. Set `SDKROOT`
to an absolute SDK path or let Crank query `xcrun`. At runtime the program
loads the system library.
See the `qsort` examples in `tests/test_c_types.py`.

A [named collection](../../SPEC.md#c-inputs-of-a-library) can supply system
libraries through its pinned `c-inputs.toml` on Linux and macOS. For example,
the [SQLite wrapper](../../libraries/sqlite/README.md) lists the Linux SONAME,
macOS dylib basename and Windows DLL name together. On Windows x64, only
the system input `sqlite3` is supported. Use an x64 Visual Studio developer
shell to select the SDK and provide `dumpbin`. The build passes the checked
`winsqlite3.lib` to the linker. Objects and archives in that manifest
remain Linux-only. The explicit `--foreign-object` option below has its own
target rules.

## Native objects and build evidence

Use one `--foreign-object PATH` per input, in the intended link order. Imports
require at least one explicit native input or system library. The Python build API takes the same
ordered inputs through `foreign_objects=`. Supply regular `.o` files or regular
GNU or BSD `.a` archives. Every object must match the host, including each
nonmetadata archive member. On Linux the linker gets a new archive of the checked
members, with an index made from their symbols: the index of the given file could
point at an object that nothing checked.

- Linux requires an ELF relocatable (`ET_REL`) with matching class, machine
  and byte order. An object that asks the linker for a further library or
  option is refused, as `#pragma comment(lib, "z")` makes Clang write: with
  `--release` or link-time optimisation the program would load a library that
  nothing names. On Windows such a request in an object is not checked yet.
- Windows accepts ordinary COFF relocatables for x64 or ARM64 matching
  the host CPU. Compile with `clang -c source.c -o source.o`. The compiler
  checks section, relocation, line, symbol and string table bounds. The
  linker resolves symbols and relocations. Import objects and bigobj
  inputs are unsupported.
- macOS accepts thin 64-bit little-endian Mach-O relocatables (`MH_OBJECT`)
  for the host CPU (arm64 or x86_64). Use Clang C objects with a macOS
  `LC_BUILD_VERSION` command. The compiler checks the load commands and
  section and table bounds. The linker resolves symbols and relocations.
  Universal binaries, iOS objects and other CPU subtypes are rejected.

Thin archives, shared libraries, LLVM bitcode and cross-architecture objects
are unsupported as `--foreign-object` inputs. On Linux and macOS use
position-independent C objects (`-fPIC`) for shared outputs.

The build resolves each input path, hashes its bytes with SHA-256, copies it into
private staging, verifies the staged hash and links the staged copy. It rechecks
source and original object inputs before publishing successful artifacts. Failed
compile/link attempts preserve existing published artifacts and native cache.
`module.native.json` records ordered original/resolved paths, object hashes,
compiler/linker identity and actual link commands. Staged paths in the commands
identify temporary build inputs and need not exist after the build. Changing
foreign object bytes triggers relinking while unchanged generated guest units can
reuse their compilation cache.

Object validation is a format check, not a native-code audit. An object can contain
constructors, destructors or interposing definitions that execute outside an
unsafe call. Supplying an object trusts it for the whole module/process, including
load and unload. Generated prototypes do not constrain those additional effects.

## Engine and runtime limits

Imports and unsafe scopes are native-only, including unused declarations or an
unsafe block without a foreign call. The interpreter, Direct Wasm, Clang Wasm and
`--target both` reject them before execution or output publication. Build foreign
programs explicitly with `--target native`; the default target is `both`.
Foreign calls have unknown allocation and side effects, propagated through guest
wrappers and recursion. They cannot establish allocation-free read-kernel evidence
or qualify for the freestanding resource profile.

C must return normally. Longjmp across guest frames, foreign exceptions and
reentry on the thread that is inside a foreign call are unsupported. Other threads
may call the C exports meanwhile. The native runtime marks an active foreign call after evaluating its
arguments, captures its result, then clears the marker. Public guest entry while
that marker is set traps. This catches synchronous reentry through generated
public entry points; it is not thread synchronization, a malicious-code defense,
or protection for internal entry points or access after the call returns. Traps,
process termination and abnormal foreign unwinding have no guest-cleanup guarantee.

## Declarations from a header: `crank bindgen`

`./crank bindgen HEADER [--match PATTERN] [-o FILE.crk]` reads a C header with
`clang -Xclang -ast-dump=json -fsyntax-only` and prints Crank declarations for
what the header itself declares (not for what it includes). It runs by hand,
never during a build; commit the output and review its diff when the header
changes.

| C | Crank |
| --- | --- |
| function | `extern "C" fn name(...) -> R;` |
| `struct` with fields | `extern "C" type Name { field: T, ... }` |
| field with explicit numeric `_Alignas(N)` or `__attribute__((aligned(N)))` | `align(N) field: T` for folded alignments up to 4096 bytes |
| `struct` with no definition, or one from an included header used only behind pointers | `extern "C" type Name;` (opaque handle) |
| `typedef` of a number, pointer or function pointer | `type name = T` |
| Linux `enum` constant | `const NAME: u32 = value` (`i32` when a value is negative). Wider Linux enums use `u64` or `i64` when Clang confirms the corresponding `unsigned long` or `long` representation. |
| `#define NAME` of the header itself that is one integer | `const NAME: i32 = value` (`u32`, `i64` or `u64` by value and suffix); a floating-point one is skipped, since a constant is never a float (E705) |
| `T *`, `const T *` | `NullableMutPtr(T)`, `NullablePtr(T)`: a header does not say that a pointer is never null |
| `void *`, `char *` | pointer to `c.Opaque`, `c.Char` |
| `R (*)(A)` | `CFn(fn(A) -> R)` |

The full enum determines the type even when `--match` selects a single constant.
On Linux, `enum flags { Low = 1u, High = 1ULL << 40, Next };` gives `Low`,
`High` and `Next` type `u64`. A parameter or record field of type `enum flags`
also uses `u64`. Bindgen skips packed and incomplete enums with no fixed
underlying type, and enums whose values cannot fit a single 64-bit integer type.

Clang verifies the ABI on x86-64 and AArch64 Linux and Windows MSVC.
Linux `long` is `i64`. Windows `long` and `unsigned long` are distinct
from the fixed-width 32-bit C types, so use `int32_t` or `uint32_t`
where the API permits it. Windows enums default to `i32`. For wider
values specify a fixed underlying type such as `unsigned long long`.
Bindgen skips a Windows enum if a value exceeds the default range and
there is no explicit underlying type.

What has no Crank form is left out, with a `// skipped NAME: reason`
line in the output and the same on stderr: unions, bit fields, variable
arguments, `static` or `inline` functions, `long double`, plain `char` by
value, arrays with no length, and every function that needs one of these.
Bindgen also skips packed layouts, record or typedef alignment attributes,
and field alignments it cannot read as a supported number from Clang's tree.
`--match` takes a regular expression on the name. A type that a matched
function needs comes along. A generated declaration that passes an included
struct by value brings in its full definition. Pointer uses share that definition.
Without a definition, a pointer to the opaque type remains valid. Bindgen
skips a function that takes or returns the incomplete type by value, even
if an earlier declaration introduced the type as a pointer target.
The output starts with the header's path and SHA-256,
the same for each project header it includes, the Clang version, the target,
the flags and the pattern. `./crank bindgen --check FILE.crk` regenerates from
what `FILE.crk` records and exits 1 with **E324** when the text differs. The
recorded paths are relative to the folder of `FILE.crk`, so the check runs from
anywhere and on any machine with the same layout.

Pass one Clang argument per `--clang-flag`. For example,
`./crank bindgen "My SDK/api.h" --clang-flag="-I/opt/My SDK/include" -o api.crk`
keeps the include option together when `./crank bindgen --check api.crk`
replays it. Bindgen writes a `// flags-json` array when a flag contains
whitespace or is empty. Other flag lists keep the original `// flags`
format. If an older file lost argument boundaries, regenerate it with
the original arguments. Relative Clang options still depend on the
working directory.

### Review raw offsets and overlapping views

Run `./crank check FILE --json` to see warnings, then
`./crank check FILE --strict-unsafe --json` to reject unverified raw
offsets (W378 becomes E378) and simultaneous slice arguments with a
raw view and a writable loan (W379 becomes E379). The same switch works
on source files with `build`, `run` and `test`.

The checker follows immutable pointer copies, literal offsets and `c.cast`
through fixed storage with known element sizes. For example, advancing
one `i32` and then four `u8` elements reaches byte eight. A view starting
there can follow a writable view of the first two `i32` elements. Starting
at byte seven instead triggers W379. A raw access extending beyond the
known allocation triggers W378.

Prefer indexing a checked slice to moving a pointer by a dynamic count.
When a call needs two regions, derive checked disjoint subslices from
one view. A guard around raw arithmetic or disjoint foreign allocations
can still trigger advice. Passing this check does not establish that a
pointer is valid. The host must still maintain lifetime and alignment.
