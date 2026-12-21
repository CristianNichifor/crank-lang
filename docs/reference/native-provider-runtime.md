# Native allocator providers

Native builds can use C-authored storage providers through a typed
`uni_allocator_provider_v1` descriptor and an opaque scoped `NativeAllocator`.
Existing `mut Allocator` helpers, including core List, Text, Map and Set `_in`
paths, accept its borrowed authority. This does not add guest raw pointers,
callbacks or allocators authored in Uni.

```uni
import "base:mem"

extern "C" allocator custom_storage;
fn main() -> mem.Error!void {
    unsafe {
        mut storage = try native_allocator(custom_storage)
        mut bytes = try buffer.reserve(u8, mut storage, 8)
        try buffer.push(mut bytes, 42 as u8)
        assert_equal(bytes[0], 42 as u8)
    }
    return
}
```

A declaration denotes a compile-time C descriptor symbol; module imports preserve
its C identity. Construction requires lexical `unsafe` and immediate `try`
binding to a direct mutable local. NativeAllocator cannot be copied, moved,
returned, embedded, cast, compared, exported through the scalar ABI or captured
by defer. Direct mutable borrows can be forwarded as `mut NativeAllocator` or
`mut Allocator`; neither borrow can close it. Lexical destruction closes the
owner. There is no guest reset or explicit-close operation.

Declarations and NativeAllocator types require native, including unused forms.
Interpreter, Wasm, `both` and freestanding builds reject them before publishing
output. Compile C implementations against `runtime/c/uni_allocator_provider.h`, supplying
an externally visible `const uni_allocator_provider_v1 custom_storage` definition.
For example, build and run with explicit trusted objects:

```sh
mkdir -p outputs/provider-inputs
clang -std=c11 -I. -fPIC -c custom_storage.c -o outputs/provider-inputs/custom_storage.o
./crank build main.crk --target native --native-artifact exe \
  --foreign-object outputs/provider-inputs/custom_storage.o -o outputs/provider
outputs/provider/program
```

The ABI requires exact version 1 and exact structure size, with mandatory
`open`, `allocate`, `release` and `close` callbacks. C code, descriptors and
storage are trusted. Descriptors/code remain immutable and valid for their
lifetime. Callbacks return normally and cannot reenter the instance, run
concurrently, unwind, longjmp, access guest storage in the background or mutate
runtime bookkeeping. `open` returns 0 for success or 1 for unavailable; other
values trap. Successful null state is valid. Failed open cleans its own partial
state and receives no close callback. Provider trust includes the entire linked
object and its constructors/destructors; ABI checks cannot audit C.

The generated `module.imports.h` declares the exact typed descriptor and includes
an emitted ABI header. Runtime emission and that copy use the same header
snapshot. `module.native.json` records ABI version, descriptor symbols, ABI-header
hash, ordered object inputs/hashes and actual link commands. Inputs use validated
native object staging and change checks; there is no dynamic symbol lookup or
implicit object discovery. Changed provider objects change the link receipt;
unchanged generated units can still reuse their content-addressed native cache.

The runtime has eight slots with FREE, RESERVED, OPEN, BUSY and CLOSING
phases. It consumes a generation before open, including failed attempts. The
27-bit generation wraps to 1, as that of an arena slot does (arenas.md). Slot exhaustion and open/allocation refusal become ordinary
`allocation failed` errors. Malformed ABI/authority/state/status, misalignment,
count underflow or close with live blocks abort with no cleanup guarantee.

An internal Native authority sets bit 63 and stores a low 31-bit slot/generation
token; intervening bits are zero. System remains zero and Arena uses an untagged
token. Native blocks use a 16-byte header with `next=1`, rounded payload size and
`state=token<<1`, reserving bit zero for release. System/Arena retain `next=0`.
`runtime/c/c_provider_domains.h` routes fresh allocation, original-owner growth and release
using complete kind/token identity. Equal Arena/provider tokens cannot alias.
Provider-free emission keeps the original domain runtime unchanged.
Providers are hosted-only: freestanding builds reject them (E212; the kernel
target, `--profile freestanding --no-trap`, reports E721), and the domains
header refuses to compile under `UNI_FREESTANDING`.

Physical requests are `16 + round_up(logical_bytes,16)` bytes, aligned to 16.
The logical limit is 64 MiB, so an exact-limit request charges 64 MiB plus 16.
Checks precede callbacks. Logical zero requests a real header, can fail, and
retains its provider through ByteBuilder adoption and growth. Guest storage alignment
above 16 is unsupported. C storage need not be zeroed; generated typed
initialization writes required initialized elements. Reserve/spare capacity
remain uninitialized. There is no provider realloc/resize/zero callback.

Growth stages a slab in the original provider, copies the initialized prefix,
publishes the replacement and releases only the old raw slab. Nested child
owners move without cloning or dropping them. Failure preserves the original
owner, initialized contents and live count. Existing exact-minimum retries use
the same provider; no System or alternate-authority fallback exists. Fresh `_in`
requests use the supplied authority; mixed-domain children retain their own
domains. Clone retains its existing default destination. A whole Map operation
is not newly transactional: a later failure can retain earlier permitted
successful growth while preserving initialized contents and ownership.

Release captures base, physical size, state and callback before C entry and never
reads a freed header afterward. Typed child destruction precedes raw slab
release. Lexical provider destruction invalidates the owning local before close;
close requires all child blocks released and runs exactly once after successful
open on normal cleanup. Guest `live_allocations()` includes System/Arena and
provider blocks, including Native zero-capacity blocks, and excludes C control
state allocations.

Static provenance extends the Arena root algebra to NativeAllocator, including
per-child roots, mutable stores, erased authority forwarding and recursive
summaries. The actual-cleanup verifier checks dependent named owners and pending
expression owners at structured cleanup boundaries. Unsupported rooted aliases
and defer captures remain rejected. Runtime tags/generations route readable live
storage; they cannot validate dangling pointers, prove lifetime safety or prevent
address-reuse hazards.

A separate post-cleanup may-effect analysis records `native_callback_effects`
and `unknown_native_provider`, propagating through recursive calls. Consuming
owned parameters, owning locals/temporaries, mutable owner parameters and
callback-capable or unknown operations conservatively count as possible
callbacks. Verification recomputes summaries from lowered IR. Allocation proofs
and key-policy checks reject possible callbacks and unknown schemas. Readonly
place/view access can remain callback-free when its full call graph has no
callback-capable work. This deliberately loses precision: a System-backed owned
local or a read-only body with a mutable owner formal can fail purity/policy
checks in a provider-enabled program. Prefer readonly/ref formals for read-only
policies. Provider-free programs omit the new evidence and retain their existing
proof schemas.

Every callback establishes slot phase and the shared instance activity marker
before C entry. Generated native exports, test entries and `uni_run` check both
provider and scalar-foreign activity, including provider-only programs. Main and
shared/module adapters use that guarded path; separate native translation units
share one runtime instance. Scalar foreign activity uses that instance's
`foreign_active` field. These markers detect synchronous public-entry reentry;
they are not locks or protection against malicious C/internal generated calls.

In a program with C exports the markers are per thread, the slots are claimed
atomically and the counts are atomic, so several threads may use providers at
once. The provider's C functions must then be safe to call from several threads; one
`state` is used by one call at a time.

The standalone `runtime/c/c_provider_runtime.h` remains independently usable by trusted C
with an explicitly zero-initialized, stable, noncopied instance. Its allocate API
accepts an initialized-byte prefix to zero; its raw grow API accepts a valid
initialized-byte prefix to move. Standalone callers supply typed ownership,
logical-capacity and cleanup proofs, call `uni_provider_entry_guard` from their
own public adapters, and manage foreign activity. That component dispatches only
Native authorities; the compiler adapter supplies System/Arena routing. Never
mix instances or pass foreign/dangling pointers. Readable retained released
storage detects double release; actually freed storage is already invalid.

Targeted validation:

```sh
python -m unittest tests.test_native_provider_runtime -v
python -m unittest tests.test_native_provider_integration -v
```

The standalone suite has three tests: non-null context identity and exactly-once
free, null-state success, failed-open generation consumption, eight-slot
exhaustion, generation wrap, physical size/alignment/zero semantics, failure atomicity,
release metadata capture and 17 isolated abort cases.

All ten integration tests passed. They cover executable/shared execution;
erased authority and zero-capacity adoption; equal Arena/provider token routing;
mixed List/Map/Set/Text ownership; preferred/exact-minimum growth retries; Map
refusal preserving entries and releasing the offered child; pending-argument
try-error and break/continue cleanup; typed descriptor/module identity and cache
receipts; unused declaration/native-only behavior; twelve callback-by-export/
`uni_run`/test reentry cases and three scalar-foreign activity bridge cases. A
missing guard exits with a distinct status so an abort fixture cannot pass
accidentally.

ASan, UBSan and LeakSanitizer (`detect_leaks=1`) passed on normal standalone
storage and integrated error/loop cleanup, mixed collections, growth retries and
Map failure cleanup. LeakSanitizer requires execution outside ptrace; tests fail
rather than silently disable leak detection. Deliberate SIGABRT subprocesses
suppress core dumps with `RLIMIT_CORE=0`. Sanitizers do not prove static lifetime
safety or absence of all stale-pointer bugs.

Provider-free emission was compared with baseline
`24d0950603909af7305631c10e26addddf72a5b9` for
`tests/pass/arena-collections.crk`, `tests/pass/allocator-authority.crk`,
`examples/native-c-interop/main.crk` and `tests/pass/text.crk`: generated C,
manifest, layouts, applicable scalar import header, native common header, module
bodies and entry source were identical. Only the baseline extraction prefix in
native-module source-path keys was normalized, with no source/body text
normalization. This is emitted-source evidence, not a byte-identity claim for
all compiled artifacts or semantic compiler identity hashes.

No timing benchmarks, commit, push or production action accompanies these
results. Broad verification is recorded separately under `outputs/native-provider-gate`.
