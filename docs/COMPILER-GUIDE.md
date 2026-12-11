# Unified — experimental compiling core

A small language implemented in Python, compiling through typed IR and C/Clang to
**standalone native executables, native shared libraries, and core WebAssembly**.
The interpreter and compiler share the checked, specialized IR.

This started as a timed prototype. It now has a tested foundational subset, real
modules, move-only buffers, inferred read-only views, last-use cleanup, enums with
exhaustive matching, and a small core library. It is still experimental: no
Rust-equivalent safety proof or compile-speed claim is made.

The [experimental snapshot quickstart](../docs/MVP-QUICKSTART.md) provides a
commit-pinned source package and native/direct/Clang Wasm smoke checks.
[Configuration application benchmarks](../benchmarks/config/RESULTS.md) compare
equivalent C, Rust, Go and Zig ports with the Unified backends.

## Project status

Original code and documentation are licensed under [Apache-2.0 OR MIT](../LICENSE),
at your option. Copyright (c) 2026 Cristian Nichifor / CN Webify.

Unified is a work in progress. See [the implementation roadmap](../docs/FOUNDATION-EXECUTION.md)
for completed, validated and pending foundations. Published benchmark archives
record specific local experiments, not universal performance guarantees.

## Run a program

From this directory:

```sh
python3 uni.py run examples/telemetry.uni
python3 uni.py run examples/telemetry.uni --backend native
python3 uni.py run examples/telemetry.uni --backend wasm
```

All three run the **whole program**, including records, arrays, generic mutable
slices, contexts, and errors. The telemetry driver remains an in-memory simulation;
it does not contact a server.

Build persistent artifacts and run the executable independently of Python:

```sh
python3 uni.py build examples/telemetry.uni -o outputs/telemetry
./outputs/telemetry/program
node wasm-call.mjs outputs/telemetry __run
```

Python 3.10+ runs the compiler/interpreter. Native compilation needs Clang; Wasm
also needs wasm-ld. Node runs the supplied Wasm host. The compiler/interpreter have no third-party
Python dependencies. Install the target toolchains separately; optional Wasmtime
validation uses its pinned Python dependency. See [CI setup](../docs/CI.md) for
reproducible runner commands and [contributing](../CONTRIBUTING.md) for the full gate.

## Try the real multi-file CLI

```sh
python3 uni.py build examples/cli/main.uni -o outputs/byte-report
./outputs/byte-report/program < examples/cli/sample.txt
node wasm-call.mjs outputs/byte-report __run < examples/cli/sample.txt
```

The app imports `core.bytes` and `core.io`, reads stdin into an owning byte buffer,
counts bytes/lines/digits, computes a byte checksum, and automatically frees storage.
Both compiled targets produce:

```text
bytes: 19
lines: 2
digits: 5
checksum: 1391
```

This checksum is a simple byte sum, not a cryptographic checksum.

## Test and inspect

```sh
python3 uni.py test examples/buffers.uni --backend all
python3 uni.py verify
python3 uni.py check examples/telemetry.uni --json
python3 uni.py ast examples/telemetry.uni
python3 uni.py ir examples/telemetry.uni
python3 uni.py tokens examples/telemetry.uni
python3 uni.py demo
python3 uni.py fmt --check examples/telemetry.uni
```

`fmt` rewrites files in the one canonical layout and `fmt --check` only
reports files that differ (exit 1); see [FORMATTER.md](FORMATTER.md).

`python3 uni.py lsp` serves the Language Server Protocol on stdio:
diagnostics, definition, references, highlights, hover, rename, signature
help, completion, inlay hints for inferred binding types, document and
workspace symbols, folding, semantic tokens, quick fixes from "did you mean"
hints and formatting. Names resolve through
the checker (an index sink records what each name was bound to), and
positions use UTF-16 columns unless the client offers UTF-32.

`test --backend all` executes embedded tests through the interpreter, native
library, and Wasm module. `verify` checks output agreement in debug and optimized
builds, expected compile-time rejections, runtime traps, and address/undefined-
behavior/leak sanitizers. Its machine-readable report is
`outputs/conformance/report.json`. LeakSanitizer needs a normal process environment;
it cannot run under a ptrace-based sandbox.

`demo` is a quicker smoke demonstration. `--steps` controls the interpreter's
execution budget. Compiled CLI executions have a 30-second launcher timeout;
directly executing a generated binary has no language-level instruction budget.

## Real programs and comparisons

Two stdin-driven programs exercise the current language without external dependencies:

- [Expression evaluator](../examples/expression-evaluator.uni): checked integer arithmetic,
  precedence, parentheses, unary minus and a summary across input lines.
- [Packet report](../examples/packet-report.uni): validates binary frames, checks their
  checksums and reports counts, payload sizes and a rolling digest.

Each has equivalent C, Rust, Go and Zig sources and documented protocols under
[benchmarks/programs](../benchmarks/programs/README.md). Run the evaluator directly:

```sh
python3 uni.py run examples/expression-evaluator.uni --backend direct-wasm < benchmarks/programs/expressions/sample.txt
```

It prints `4 20`. The playground also accepts expression input in its Wasm input
field. For packet input, follow the binary sample in the
[packet protocol](../benchmarks/programs/packets/README.md).

Validate identical results before collecting measurements:

```sh
python3 benchmark_programs.py validate
python3 benchmark_programs.py measure --samples 5
```

Reports include exact inputs/results, versions, flags, source/artifact hashes and
raw timings. Native process latency, Wasm guest execution and compilation stages
are separate measurements; build cache and buffering differences are documented.
The [recorded local baseline](../benchmarks/programs/RESULTS.md) includes all raw samples.

## Experimental direct Wasm

The supported scalar, aggregate, error-handling, ownership and capability features can emit `.wasm` directly from Python, without Clang or WAT
conversion tools. The default Wasm backend still uses Clang and supports the full
current language.

```sh
python3 uni.py test examples/direct-scalar.uni --backend direct-wasm
python3 uni.py run examples/direct-scalar.uni --backend direct-wasm
python3 uni.py build examples/direct-scalar.uni --target wasm --wasm-backend direct -o outputs/direct-scalar
node wasm-call.mjs outputs/direct-scalar factorial 5
python3 benchmark_direct.py stage1
python3 uni.py test examples/direct-aggregates.uni --backend direct-wasm
python3 uni.py test examples/direct-errors.uni --backend direct-wasm
python3 uni.py test examples/direct-ownership.uni --backend direct-wasm
python3 uni.py test examples/direct-capabilities.uni --backend direct-wasm
```

This supports every numeric scalar plus bool/void, checked arithmetic/casts,
local bindings and assignment, calls/recursion, concrete generic specializations,
if/while, break/continue, short-circuit booleans, assertions and sqrt. Stage 2 adds
fixed arrays, records, plain enums and exhaustive matching, structural equality,
aggregate arguments/results, and mutable parameters with checked addressable storage.
Slice views, checked ranges, inferred-origin returns, and read-only/mutable for-loops
are supported too. The reserved stack is bounded to `[1024, 65536)`; exhaustion traps.
Stage 3 adds non-owning error unions (including nested unions and `!void`), `fail`,
`try`, lazy `catch`, and immutable UTF-8 strings. Error-returning main prints its
unhandled error and returns 1; runtime traps remain uncatchable.
Stage 4 adds numeric zero-initialized buffers and explicitly filled copyable aggregate
buffers, independent clones, explicit moves, recursive owner
destruction, and deferred calls on normal and early exits. Freed blocks are reused;
allocation failures return language errors. Traps do not run cleanup.
Stage 5 adds lexical `using`/`with` contexts, formatted `print`, and synchronous
`read_stdin`/`write_stdout` host I/O. Internal calls pass a hidden context pointer;
public exports remain scalar and context-free. Unsupported lowering produces `W001`. Every concrete function is checked,
including unused functions and dead branches; uninstantiated generic templates
remain outside concrete IR. Direct builds do not accept `--release`.

Direct builds write `module.wasm`, `module.json`, and `module.ir.json`; they emit no
C. I/O imports use the existing JavaScript `env` host contract; error-returning main
also imports `env.write` for its failure diagnostic. See [HOST-ABI.md](../HOST-ABI.md).
Aggregate/addressable programs use a bounded shadow stack in
linear memory; scalar-only programs retain the memory-free representation.
Static string bytes occupy additional memory above the stack, sized at compilation.
Owning programs allocate from a growable heap above the static data; non-owning
programs retain fixed memory. See `examples/direct-ownership.uni` for reuse and cleanup.
The aggregate calling convention is internal; public exports remain scalar.
`test --backend all` retains the three full-language
reference execution paths. `verify` additionally compares every supported fixture
against direct Wasm and records unsupported cases separately. Differential tests
include aggregate snapshots, borrowed backing, stack recovery, seeded scalar programs,
numeric boundaries, and exact float bits except
NaN payloads. Node runs the main differential corpus; the second-engine harness
uses SpiderMonkey through GJS when available.

## Browser and terminal playgrounds

```sh
python3 uni.py playground
# Open http://127.0.0.1:8765

python3 uni.py play
```

The browser can interpret/check/test edited source, inspect its AST, and **compile
and run the current source as Wasm**. Select Clang for the full language or Direct
for the supported subset; start with `direct-scalar.uni`, `direct-aggregates.uni`, or `direct-errors.uni`. Compiling
also loads the current program’s public exports into the call panel. Wasm executes in a worker with a five-second
timeout. The export panel initially loads the prebuilt numeric example; compiling replaces
it with your current program’s exports. To rebuild the initial example, run `python3 uni.py build examples/numeric.uni`.

The editor works with one in-memory source file; use the CLI for real module
imports. It does not save edits. The server binds to loopback only; Ctrl+C stops it.
Browser Wasm stdin is empty; browser interpretation has no stdin access. The CLI
provides actual stdin/stdout through the explicit `IO` capability.

## The implemented language

| Facility | Interpreter | Native / core Wasm |
|---|---|---|
| Functions, local inference, UFCS | Yes | Yes |
| Records and fixed arrays | Value copies | Value copies |
| Immutable bindings / exclusive mutable arguments | Checked | Same checks |
| Numeric type-parameter generics | Concrete IR specializations | Concrete specializations |
| Read-only slices | Inferred origins and local/returned views | Pointer/length views |
| Move-only `Buffer(T)` | Explicit moves and cleanup | Allocated storage, moves, cleanup |
| `context`, `using`, `with` | Scoped contexts | Hidden context pointer |
| `!T`, `try`, `catch` | Typed results | Tagged result structs |
| `defer`, block/return/error/loop cleanup | Yes | Yes |
| `if`, `while`, `for`, `break`, `continue` | Yes | Yes |
| Selective imports, private declarations and record fields | Yes | Yes |
| Stdin/stdout through `IO` | CLI | Native / Node host |
| Embedded tests | Yes | Yes |
| Public foreign ABI | — | Scalar C ABI / core Wasm exports |

Records can declare `private field: T` to enforce module-owned invariants.
Only the defining module can construct a record with private fields or access
those fields; callers use exported functions while retaining normal whole-value
ownership. Generic specialization preserves the defining module's access rights.
See the [private-field example](../tests/pass/private-fields.uni).

Types include `bool`, `i32`, `i64`, `u8`, `u32`, `u64`, `usize`, `f32`, `f64`,
`str`, fixed arrays `[N]T`, read-only views `[]T`, buffers `Buffer(T)`, records,
enums, and error unions `!T`. `usize` is explicitly **64-bit on both targets**, not the
host pointer width. Strings are immutable UTF-8 literals; `.len` counts bytes.

### Ownership and cleanup

```text
fn consume(data: Buffer(u8)) -> usize {
    return data.len
} // data is destroyed here

fn example() -> !usize {
    let original = try buffer(u8, 8)
    let duplicate = try clone(original)
    return consume(move duplicate)
} // owners are cleaned up on success or error
```

- Scalars, fixed arrays, records, and enums without owners copy by value.
- Buffers and aggregates containing buffers are move-only. `move value` transfers
  the complete binding; `clone(buffer)` explicitly duplicates storage and can fail.
- Array/record/enum construction can take moved owners. Partial field/element moves
  and replacing owning bindings are rejected. Owning buffers support scoped
  read-only element iteration without copying owners.
- Parameters of owning types consume their arguments. Slice parameters borrow;
  mutable parameters require an explicit `mut` call argument.
- A moved or possibly moved binding cannot be used. Moving outer owners in loops
  is conservatively rejected. Overlapping access is checked by binding identities and inferred view roots.
- A move cannot invalidate an earlier operand, a destination, a borrowed call
  argument, or a pending deferred call.
- Owners are released after their last statically established use, at statement
  boundaries. Live views and deferred uses extend their lifetime. Control-flow
  analysis is conservative; exit cleanup also covers return, `try`, and loop exits.
  Unconsumed expression temporaries are released at the full statement boundary.
  Each `while` condition releases its temporaries after capturing the boolean,
  before the body runs or the loop exits.
- Deferred calls run in reverse registration order before automatic destruction.
  They evaluate their arguments at scope exit, use bindings resolved where they
  were declared, return `void`, and cannot propagate or transfer ownership.

`buffer(T, length) -> !Buffer(T)` allocates zero-initialized numeric elements.
`buffer_fill(length, value) -> !Buffer(T)` infers the element type and initializes
each element with an independent copy of the value. It supports numeric scalars,
bool, concrete fixed arrays, ordinary records and copyable enums recursively of those types.
Count and value evaluate once, in that order, even for empty or oversized requests;
an error from either operand propagates before allocation. Strings, slices, owning enums,
errors, contexts, generic element types and owning elements remain excluded.
`clone` creates independent backing storage, including nested record/array values.
Try the [record-buffer byte histogram](../examples/record-buffer.uni).

For admitted copyable elements and finite nested owning records, enums, arrays and buffers,
`buffer_reserve(Item, capacity)` creates a valid
empty collection and `buffer_push(mut items, move item)` transfers one item into
it. Push never grows implicitly; a full push consumes and destroys the offered item, returns
`buffer full`, and preserves the existing prefix. Cleanup visits only committed
elements. Scalar projections and call-scoped mutable field/inner-buffer arguments
are supported. Cloning owning elements remains excluded. Read-only
iteration and owning-element slices use aliases; their backing storage remains
tied to the original owner.
`buffer_pop(mut items)` returns the last element or returns `buffer empty`, retaining
reserved backing. `buffer_grow(mut items, minimum)` explicitly increases capacity;
allocation failure leaves all existing elements intact. Growth temporarily needs
both old and new backing. Try the [pop and growth example](../examples/owning-buffer-growth.uni).
Try the [owning chunk collection](../examples/owning-buffer.uni), and see the
[precise admission and transfer contract](../docs/OWNING-BUFFER-TEST-CONTRACT.md).

The allocator has
process/instance lifetime: native storage uses malloc/free; Wasm uses linear-memory
blocks with a reusable free list. A deterministic 64 MiB **per-allocation** limit
makes failures testable. This is not a custom scoped allocator API, a total heap
quota, or a sandbox resource limit. Wasm memory is reused, not returned to the host.

`live_allocations()` exposes allocation accounting for tests. Custom allocator
provenance and buffers stored in contexts are intentionally not supported yet.

### Enums and exhaustive matching

```text
enum Message { Empty, Count(i32), Bytes(Buffer(u8)) }

fn describe(message: Message) -> i32 {
    match move message {
        Message.Empty { return 0 }
        Message.Count(value) { return value }
        Message.Bytes(bytes) { return bytes.len as i32 }
    }
}
```

Construct values with `Message.Empty()`, `Message.Count(42)`, or
`Message.Bytes(move buffer_value)`. Every variant needs exactly one match arm.
Unit patterns omit parentheses; payload patterns bind an immutable local, or use
`Message.Bytes(_)` to discard the payload with automatic cleanup.

Enums copy when all their payload types are plain values. If any variant contains
an owner, the entire enum is move-only, including its unit variants. `match move`
consumes a named owning enum and transfers its active payload into the arm. Nested
matches handle nested enums. Equality compares the variant and its active payload.
`match borrow place` inspects a stable enum without consuming it. Wildcard arms,
guards and match expressions remain unsupported.
`print` rejects enums and other aggregates containing an error union (`E193`),
regardless of the active variant. Match and handle the error before printing its
supported payload. Structural equality has no general constant-cost guarantee.

```sh
python3 uni.py run examples/enums.uni --backend wasm
python3 uni.py test tests/pass/enums.uni --backend all
```

### Bounded integer compile-time parameters

```text
fn prefix(comptime T: Type, comptime N: usize, values: []T) -> []T
where N <= 1024 {
    return values[0..N]
}
```

Call it as `prefix(i32, 3, data)`. Array signatures can use `[N]T` and affine
lengths such as `[2 * N + 1]T`. Requirements are checked at compile time, with
explicit limits on expression size and specialization count. Runtime slice bounds
are still checked. This is a bounded expression language, not arbitrary compile-time
execution; [SPEC.md](../SPEC.md) defines the limits and proof rules.

```sh
python3 uni.py run examples/comptime.uni --backend wasm
python3 uni.py test tests/pass/comptime.uni --backend all
```

Scoped borrowed access allows `match borrow value` to inspect an enum without
consuming it, and `for row in rows` to visit owning-buffer elements without copying
them. Aliases are immutable and keep their original root alive and frozen until
scope cleanup completes. Inner copyable buffers can feed read-only slice helpers;
returned views require a read-only slice or `ref` parameter origin. Try the
[length-prefixed row visitor](../examples/borrowed-visitor.uni), which visits an owning
enum twice before consuming it. See the [borrow contract](../docs/BORROWED-ACCESS-CONTRACT.md).

Concrete generic records and enums use explicit type arguments, for example
`type Box(comptime T: Type) { value: T }` and `Box(i32) {value: 7}`.
Each instance retains ordinary value, ownership and borrow rules. Try the
[generic data example](../examples/generic-data.uni), which uses numeric and owning
instances of the same templates. See the [supported subset and limits](../docs/GENERIC-DATA-CONTRACT.md).

Generic functions can accept and return these data shapes using explicit
`comptime T: Type` arguments. [core.fixed_buffers](../core/fixed_buffers.uni) implements
filled fixed buffers and checked copying access in Unified itself. Run the
[importing example](../examples/generic-functions.uni); see the
[definition and specialization rules](../docs/GENERIC-FUNCTIONS.md).

[core.owned_list](../core/owned_list.uni) adds library-defined construction, append and
LIFO extraction for admitted copyable and nested owning elements. Append normally doubles full capacity
with checked arithmetic, retrying the exact minimum once if the larger allocation
fails. Repeated fallback can still cause quadratic relocation; reserve known counts.
`buffer_capacity` reads logical buffer capacity without consuming the owner.
Every buffer now carries capacity; legacy constructors expose capacity equal to
length. `move` of a complete copyable local copies and preserves its source.
The [storage example](../examples/storage-collections.uni) prints `123` and checks
that all allocations are released; see the [operational contract](../docs/OPERATIONAL-CONTRACT.md).
The [owning rows example](../examples/owning-rows.uni) combines owning enum variants,
nested buffers, relocation, borrowed traversal and popped-owner cleanup. Storage
elements have a 64-edge type-height bound; recursive nominal types remain excluded.
The [owned packet reporter](../docs/OWNED-PACKET-REPORT.md) parses real binary frames,
visits their owned payloads and consumes them in reverse frame order. Failed append
preserves existing entries and destroys the offered owner once. This library uses
the existing compiler primitives without new syntax or code-generation changes.

[ByteBuf](../docs/BYTEBUF.md) builds owned bytes with reserve, append and clear/reuse.
Finishing transfers the initialized bytes into `Buffer(u8)` without copying;
reserved-empty finish releases its backing. The [binary chunk joiner](../examples/bytebuf-join.uni)
exercises embedded NUL/non-UTF-8 bytes and failure cleanup.
[core.utf8.validate](../docs/UTF8.md) checks an existing read-only byte slice without
allocation. The [UTF-8 echo example](../examples/utf8-echo.uni) preserves valid bytes
exactly and rejects malformed input before echoing it. Validation does not create
an immutable Text type or protect bytes from later mutation.

The [configuration parser](../docs/CONFIG-FORMAT.md) combines UTF-8 validation,
ByteBuf decoding and an owned List into a source-library application. It supports
sections and quoted values, reports typed original-byte spans, and rejects duplicate
section/key pairs. Run `python3 uni.py run examples/config-report.uni < examples/config/sample.cfg`.
This deliberately small format is not TOML. Duplicate detection currently scans
prior entries and has quadratic worst-case work; performance measurements remain pending.

### Read-only views without lifetime annotations

```text
fn middle(values: []i32) -> []i32 {
    return values[1..3]
}

fn main() {
    mut data = [4]i32 {10, 20, 30, 40}
    let center = middle(data)
    print(center) // [20, 30]; no element copy
    data[0] = 99 // allowed after center's final use
}
```

`data.view()` borrows the entire collection. Ranges are half-open and checked.
The compiler infers **all possible origins** of returned views and prevents their
backing storage from being moved, mutated, or freed while those views are live.
Returning a view into a local array, temporary, or consumed buffer is rejected.
Read-only slice and `ref` parameters can supply returned views, including the
success view of a fallible `![]T` result. Stored or returned ref-backed
views require an exact-type stable argument place. `core.text.as_bytes(text)`
borrows Text bytes without allocation, including Arena-backed Text. Local views use `let`;
stored views and mutable returned views remain unsupported. Admitted owning
elements can also be borrowed as read-only `[]T`, including nested records, enums
and buffers. `core.owned_list.as_slice(T,list)` exposes the initialized prefix
without allocating or transferring elements.

Map/Set shared lookups can return `!ref T`: a nonowning reference on success or
`key not found`. The result pins its collection and backing domains, including
before an error wrapper is inspected. Several shared results may coexist;
mutation, removal and relocation remain excluded while they are live. No owning
value is copied. See the [borrowed lookup contract](../docs/BORROWED-LOOKUP.md) and
[example](../examples/borrowed-lookup.uni). Read-only collection traversal is covered
by the [owning-slice contract](../docs/OWNING-SLICES.md) and
[example](../examples/owning-slices.uni).

`core.views` supplies generic `take` and byte-oriented `trim_ascii`. Try:

```sh
python3 uni.py run examples/views.uni --backend native
python3 uni.py test tests/pass/origins.uni --backend all
python3 benchmark.py local --target wasm
```

Benchmark reports contain frontend/build/runtime timings and Wasm sizes for two
small workloads. They are local measurements, not cross-language comparisons.

### Capabilities and I/O

```text
fn echo() -> !void using IO {
    let bytes = try read_stdin()
    try write_stdout(bytes)
    return
}

fn main(host: Host) -> !i32 {
    with IO = stdio(host) {
        try echo()
    }
    return 0
}
```

`IO` is a compiler-provided empty capability type. Input/output intrinsics require
it; missing capability access is a compile-time error. Other contexts are ordinary
user declarations with fields. `using C` becomes a hidden pointer parameter;
`with C = value { ... }` creates a scoped owning context value. Nested contexts
restore the outer binding. Contexts cannot contain heap owners in this version.

Capabilities describe language-level dependencies. They are **not a security
sandbox** for foreign code. The built-in allocator has runtime state, and diagnostic
`print` does not require `IO`; neither is claimed to satisfy the original proposal's
zero-global-state goal.

### Modules and core library

```text
// math.uni
export fn twice(x: i32) -> i32 { return x * 2 }

// main.uni
import math.{twice}
fn main() { print(twice(21)) }
```

Imports resolve relative to the importing file. `core.*` additionally resolves to
the bundled core directory. Only exported functions/types/contexts may be imported.
Private declarations get distinct module identities; cycles, missing exports, and
conflicting imports are rejected. Local bindings cannot shadow module symbols.
There is no package registry or dependency manager.

`core.bytes` provides byte analysis; `core.io` provides explicit-capability I/O
wrappers. Fundamental numeric types and allocation intrinsics remain compiler
primitives; they have not been moved into an intrinsic-backed library type system.

### Numeric and evaluation rules

Arguments, operands, and constructor fields evaluate left to right. Compound
assignment captures its original left value before evaluating the right operand.
Boolean operators and `catch` short-circuit. Return values are captured before
cleanup.

Integer arithmetic and casts are checked; indexing is bounds-checked. Integer
division truncates toward zero and remainder has the dividend's sign; a zero
divisor traps in both. `f32` and `f64` arithmetic follows IEEE 754 and never
traps: division by either signed zero gives an infinity, or NaN for `0.0 / 0.0`,
identically on every backend. Non-finite/out-of-range float-to-integer
conversions trap. `f32` rounds at operation boundaries. Numeric
casts use `as`. Out-of-range literals are rejected during compilation.

Native traps terminate the child process; Wasm traps raise a host error. Automatic
cleanup is guaranteed for language control flow and error unions, **not** for traps,
process termination, or host exceptions. The test runner disables child core dumps.

## Freestanding Wasm kernels

Build a heap-free kernel without host imports:

```bash
python3 uni.py build examples/freestanding-kernel.uni --target wasm --profile freestanding --wasm-backend direct -o outputs/freestanding-direct
python3 uni.py build examples/freestanding-kernel.uni --target wasm --profile freestanding --release -o outputs/freestanding-clang
node wasm-call.mjs outputs/freestanding-direct checksum 12345 100000
```

The profile checks reachable functions and emitted Wasm. `module.profile.json`
records the retained functions and artifact evidence. The default remains hosted;
freestanding native targets and bounded allocator substitution are not implemented.
See the [profile contract](../docs/FREESTANDING.md) and
[kernel benchmark](../benchmarks/freestanding/README.md).

To fix a Wasm instance's linear memory at two pages (128 KiB), add
`--wasm-memory-pages 2`. The budget includes static data, the reserved stack and
allocator overhead; it is not a total host-memory bound. Budgeted artifacts include
`module.memory.json`. See [fixed-memory behavior](../docs/BOUNDED-MEMORY.md).

The [archived checksum measurements](../benchmarks/freestanding/results/ad7a5b1/report.md)
include exact raw results. For this kernel, direct Wasm has a smaller artifact and
faster build, but a much slower first call than Clang Wasm; warm performance is
closer. These are workload-specific measurements with warm caches and uncontrolled
activity outside this project.

Valid literal-count shifts now emit inline Wasm while preserving left-shift
overflow traps, including the narrower `u8` bound. Dynamic and invalid counts
retain the generic checked path. The [paired literal-shift comparison](../benchmarks/freestanding/literal-shifts/results/ce92248/report.md)
measured 590→536 bytes and a 39.922→29.403 ms first-call median for the checksum;
warm median was slightly slower, 2.600→2.710 ms. These measurements establish
neither a general runtime speedup nor a V8 tiering explanation.

## Generated artifacts and ABI

Native builds use [per-module object caching](../docs/native-incremental.md).
Repeated builds in the same output directory reuse matching objects; frontend
checking and linking still run. Runtime benchmarks and incremental build timings
measure different costs.

`build` writes:

- `program`: standalone native executable when the source has `main`.
- `module.so`: native library with exported functions and compiled test entries.
- `module.wasm`: core Wasm with memory and declared entry exports.
- `module.h`: C declarations for public scalar exports.
- `module.json`: export names, symbols, and scalar signatures.
- `module.ir.json`: checked, concrete typed IR with source locations.
- `module.layouts.json`: internal native64/wasm32 sizes, alignments, and field offsets.
- `module.c`: inspectable generated C.

`--target native|wasm|both` selects targets. For example, `--target native --native-artifact exe`
links only `program`. Use `shared` for `module.so` or `both` for both native binaries.
Explicit `exe` and `both` require `main`. By default, native builds link the shared library
and add the executable when `main` exists. With `--target both`, Wasm is built as well.
The CLI lists the artifacts produced by the current build. Use a fresh output directory
to exclude artifacts from earlier builds. `--release` enables Clang `-O3` for native and `-O2` for Wasm;
fast-math and floating-point contraction stay off.
Both modes use Clang; there is no separate fast debug backend. Storage schemas
drive the C declarations and compile-time layout assertions. Native builds currently
require 8-byte pointer size/alignment and the modeled scalar alignments; unsupported
ABIs fail compilation. Wasm uses 4-byte pointers and 64-bit lengths. Layout metadata
is an internal implementation contract, not a public aggregate ABI. Numeric/access
plans, ordered evaluation recipes, and typed cleanup plans now drive C generation;
structured control flow and intrinsic rendering remain in the C backend. Public exports
currently require scalar parameters/results and no ambient capability. Export a
scalar adapter around richer internal functions when needed.

`main` takes no parameters and returns `void`, `i32`, `!void`, or `!i32`. Its value
is an exit status, not printed output. An unhandled returned error is printed and
produces exit status 1. Wasm uses the generated `uni_run` entry and explicit host
imports for output/input. This is not WASI or a Component Model component.

## Boundaries and next steps

No stored or mutable returned views, user-defined destructors, automatic last-use moves, general comptime execution, general symbolic constraint solving,
raw pointers, user-defined allocators, C imports, async, threads, match expressions, closures, dynamic dispatch,
package manager, LSP, or self-hosting.

There is no formal safety proof or production stability guarantee. Parser tokens
preserve trivia and spans, but this is not a persistent green/red syntax tree.
Diagnostics have structured codes and locations, not automatically proven fix-its.

See [SPEC.md](../SPEC.md) for the current contract and [V2-REVIEW.md](../V2-REVIEW.md) for
how the supplied v2 proposal relates to this implementation. [ROADMAP.md](../ROADMAP.md)
records the remaining foundation milestones. The project has a local-only Git
repository on `dev`, with signed checkpoint commits. It remains standalone: no existing product repository, deployment, or system configuration
was changed, and no remote repository was created.
