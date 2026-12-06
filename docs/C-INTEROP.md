# Native scalar C imports

The native backend supports explicit C function imports with fixed scalar
signatures. This is an unsafe boundary into trusted native code. It does not
provide a sandbox or extend the language's memory-safety guarantees to C.

## Build the example

From the repository root on a supported Linux native ELF host, with Clang:

```sh
mkdir -p outputs/native-c-interop-inputs
clang -std=c11 -fPIC -c examples/native-c-interop/scalar.c \
  -o outputs/native-c-interop-inputs/scalar.o
python3 uni.py build examples/native-c-interop/main.uni --target native \
  --foreign-object outputs/native-c-interop-inputs/scalar.o \
  -o outputs/native-c-interop
./outputs/native-c-interop/program
```

The program prints `42` and exits with status zero. The nested example directory
keeps this native-only program outside the ordinary four-engine example discovery.
The build also emits the usual native shared library by default; use
`--native-artifact exe`, `shared`, or `both` to select products explicitly.

## Source contract

```uni
extern "C" fn example_add(a: i32, b: i32) -> i32;

export fn add(a: i32, b: i32) -> i32 {
    unsafe {
        return example_add(a, b)
    }
}
```

An extern declaration has no body and ends with a required semicolon. Only the
`"C"` ABI is accepted. An omitted result means `void`.

| Uni type | C prototype type |
| --- | --- |
| `i32` | `int32_t` |
| `u32` | `uint32_t` |
| `i64` | `int64_t` |
| `u64` | `uint64_t` |
| `f32` | `float` |
| `f64` | `double` |
| `void` (result only) | `void` |

No other types cross this boundary: this excludes bool, u8 and other narrow
integers, usize, pointers, references, slices, strings, arrays, records, owners,
error unions and allocation authorities. Mutable/read-only parameter modifiers,
comptime parameters, constraints, capabilities (`using`), variadics, function
values and callbacks are unavailable.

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
Scalar arguments evaluate once, from left to right, before entering C. An early
try failure prevents later argument evaluation and the foreign invocation.

## Names and module visibility

The declaration spelling is the exact C linker symbol, preserved when Uni modules
rename their internal function identities. Selective imports and normal module
privacy apply. `export extern "C" fn ...;` makes the declaration visible to Uni
importers; it does not create a callable guest export adapter. Export a guest
wrapper when an adapter is needed.

Declarations of the same C symbol across modules may share an identical scalar
signature; their native prototypes are coalesced. Conflicting signatures are
rejected. Reserved C identifiers, `main`, and generated `uni_`, `UNI_`, and
`u_function_` names are rejected. The generated `module.imports.h` records the C
prototypes; `module.h` describes guest exports.

The unsafe author must ensure the linked definition actually matches its declared
prototype, calling convention and behavioral preconditions. Object format and
symbol-name agreement cannot establish that contract. Wrong prototypes or C
undefined behavior can corrupt the whole process. Missing definitions fail at
link time.

## Native objects and build evidence

Use one `--foreign-object PATH` per input, in the intended link order. Imports
require at least one explicit object input. The Python build API takes the same
ordered inputs through `foreign_objects=`. Paths are object inputs, not linker
flags. Accepted inputs are regular `.o` files with a matching native Linux ELF
relocatable (`ET_REL`) header, class, machine and byte order. Archives, shared
libraries, LLVM bitcode and cross-architecture objects are unsupported. Shared
outputs normally require position-independent C objects (`-fPIC`).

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

C must return normally. Longjmp across guest frames, foreign exceptions, callbacks,
same-runtime reentry and concurrent/background access to the guest runtime are
unsupported. The native runtime marks an active foreign call after evaluating its
arguments, captures its result, then clears the marker. Public guest entry while
that marker is set traps. This catches synchronous reentry through generated
public entry points; it is not thread synchronization, a malicious-code defense,
or protection for internal entry points or access after the call returns. Traps,
process termination and abnormal foreign unwinding have no guest-cleanup guarantee.
