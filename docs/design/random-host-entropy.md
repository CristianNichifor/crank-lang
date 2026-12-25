# Host-provided random bytes

Status: built, with option B of section 2 (`random.access`, `random.fill`). The
current contract is in [SPEC.md](../../SPEC.md), "Random numbers library", and
[HOST-ABI.md](../../HOST-ABI.md). The text below is the proposal as reviewed on
`dev` at `07405efc` (#236). Why core maps do not take a seed from here:
[keyed-hash.md](keyed-hash.md).

## 1. Scope and existing code

`core:random` already supplies the deterministic `Random` generator, seeded
with `from_seed` and advanced explicitly by the caller. Its sequence and
allocation behaviour are specified in [SPEC.md](../../SPEC.md), "Random
numbers library", and [random.md](../reference/random.md). Keep this API
pure and reproducible. The next slice asks the host for random bytes in a
caller-owned writable slice, for seed material and other uses of the host's
random source. Existing generator and map seeding semantics continue to apply.

The recorded design in [parity-audit.md](../status/parity-audit.md), S7, and
[language-gaps.md](../status/language-gaps.md), §4.5, places the operation in
`core:random` under explicit authority descended from `Host`. The host is
trusted to provide its chosen OS or runtime random source. Tests of the
boundary can establish whether it fills the requested bytes and reports
failures. Source quality depends on the selected host provider.

## 2. Public surface and authority

The following fragments use current declaration syntax. They describe the
proposed interface and are excluded from executable documentation examples.

```crk
pub type RandomAccess { private rights: u32 }

pub error Error {
    PermissionDenied = "permission denied",
    Unavailable = "host random unavailable",
    Failed = "random fill failed",
}

export fn fill(access: ref host.RandomAccess, into: mut []u8) -> Error!void
```

The type belongs in `core:host`, the error and function in `core:random`.
`RandomAccess` is a narrow, handle-less authority. It is minted through the
root `Host`, affine like `ProcessAccess`, with private fields and one fill
right. It owns no OS resource, so there is no close obligation. A
package-visible helper in `core:host` checks the right.
The resolver already marks types in bundled `core:host` as capabilities.
Verify that the existing rules apply to the new type, including construction,
casts and comparison (E141), private fields (E206), element storage (E144),
implicit copying or use after move (E160), and C exports (E325).

The root shape needs a decision before implementing it.

| Option | Call site | Consequence |
| --- | --- | --- |
| A. Dedicated leaf | `try random.fill(ref system.random, mut bytes)` | Matches the older design and `host.process`. Adding a field to the existing `Host` record changes its layout and minting even for applications with no entropy call. Establish the unused-cost condition before accepting it. |
| B. Derived narrow token | `let entropy = random.access(ref system)` followed by `try random.fill(ref entropy, mut bytes)` | A pure package-only constructor in `core:host` derives the token from `ref Host`. The public `random.access` provides the narrow token. The existing root layout and minting stay unchanged. Current `time.monotonic(host)` also derives authority from `Host`, through a compiler builtin. B would use ordinary library functions. This changes the older `host.random` call shape. |

Prefer option B unless A can demonstrate neutral cost for existing
host-using programs without introducing new language machinery. Keep the
root-to-leaf choice explicit and pass only the leaf below `main`. Option B
would add `pub fn access(system: ref Host) -> host.RandomAccess` to
`core:random`, delegating to a package-visible constructor that requires the
root. Obtaining authority alone performs no random call. A full root may
derive several leaves, each with the fill right. No public constructor of an
empty-rights leaf is proposed. Exercise that case through a core-only fixture.
Leave task sharing and parallel fills out of this slice. Keep fills on the
caller under today's task effect rules.

Add the proposed `random` permission to the existing per-library registry
(`crank_lang/semantics/host_uses.py`). An entropy call reachable through
ordinary calls, function values, tasks or callbacks charges `random` to
the code that supplies the call, using the existing ownership-of-library
rules. E410 denies missing permission when a table is present, subject to the
existing project-test exemption. E414 catches invalid permission declarations.
A reachable fill is charged even when its destination is empty. No permission is required for deterministic
`Random` operations. The low-level host intrinsic remains reserved to core
modules (E204). The freestanding profile refuses reachable entropy (existing
host-effect rule). Deterministic random remains admissible wherever it is
today.

The current SPEC permission table includes `process`. Its later E414 prose
still lists `process`, `network` and `random` as unknown. Update the random
permission description when the design is implemented and reconcile the stale
statement then.

## 3. Fill and failure semantics

On success every byte of `into` has been filled by the host. The function
borrows the destination exclusively and neither owns nor grows it. It requires no Crank allocation, and a valid zero-length
request succeeds without contacting the host. A denied token fails before
touching storage, including an empty destination. Out-of-range views keep the
ordinary slice checks and are never passed to a provider.

On host failure the requested destination has unspecified contents. Some
prefix or partial chunk may have changed, and the caller must treat the whole
requested range as invalid for subsequent use as random bytes. Bytes outside
the range retain their prior contents. There is no successful short fill or
automatic fallback. The caller may discard the result or request a new fill
of the entire range. The error carries no count because some providers
return only status. All-or-nothing or wipe-on-error semantics would require
a separate decision about storage or write costs.

The library requests chunks of at most 65,536 bytes from the provider.
Compute the next chunk using `remaining = into.len - at` before forming `at + length`, then lend that
subslice with the existing mutable-slice rules. This preserves full 64-bit
`usize` lengths on a native target and avoids truncating a Wasm count. The
cap also permits a direct Web Crypto call (see §5). The chunk loop supports
public buffers larger than this bound. Adapters may subdivide a chunk for
the OS. Each accepted chunk must be filled completely before advancing.

`PermissionDenied` covers insufficient token authority and a provider's
explicit permission refusal, `Unavailable` covers an absent or unsupported
provider, and `Failed` covers all other provider failures. None of these
conditions yields seeded, timing-based or other substitute bytes.

## 4. Compiler boundary and zero unused cost

Add one proposed core-only intrinsic `host_random_fill(mut into: []u8) -> i32`
for a bounded chunk. Its status is `0` for a complete fill, `-2` for no
provider, `-5` for denial and `-1` for other failure, following the
existing file-call negative-status convention in [HOST-ABI.md](../../HOST-ABI.md).
The wrapper maps statuses to `random.Error`. Unexpected nonzero statuses
fail closed. The raw intrinsic is inaccessible to application modules.

### Implementation locations and responsibilities

- In `crank_lang/frontend/builtin_registry.py`, classify the operation as
  reserved, IO/host effect, with no purity or task-safe claim. Follow the
  `host_stdin_read`/`host_file_read` path in `frontend.py`, including
  `read_into_view`, ownership/origin and exclusive borrow validation.
  Cover malformed and read-only views before lowering.
  Verify the `no_native_callback`, `no_owner_effect` and `profile_host`
  classifications used by `host_stdin_read`. The `no_native_callback` flag
  records that the operation cannot invoke native allocator-provider
  callbacks.
- In `crank_lang/semantics/host_uses.py`, `function_effects.py`, the profile and
  task analyses, charge the new effect and retain conservative call/inline
  ordering. Exclude random fills from the direct-file-read eligibility
  classification introduced in #234. Update every relevant intrinsic registry
  and effect diagnostic test together.
- In `crank_lang/backends/c/backend.py`, track a dedicated `uses_random` flag in
  lowering and include a focused runtime header only when a reachable fill
  requires it, as `uses_files` includes `c_files_runtime.h`. Avoid adding OS
  headers or linker libraries to unrelated programs. Include the dependency
  in runtime/source identity and build facts. Windows linking and external
  emitted-C/static-library recipes must describe the dependency only for
  artifacts using this capability.
- In `crank_lang/backends/direct_wasm/direct_wasm.py` and `direct_wasm_io.py`,
  add a reachable-only entry in `IMPORTS` and lower one checked mutable view,
  as with `host_stdin_read` and `emit_into`.
  `crank_lang/backends/shared/wasi_target.py` must recognize and lower the
  same operation under `--wasi` on both Wasm backends.

The new feature must add no cost when unused (§6). A new RNG import,
header body, startup initialization, link library or instruction cost in an
unused case fails this rule. The root shape remains a review decision until
this is proven.

## 5. Host adapter design

Each adapter must fill exactly the chunk and translate outcomes into the
same statuses. No OS-specific error escapes as a language value. The
following candidate APIs are documented by their respective providers.
Actual adapter availability, toolchain linkage and error mapping must be
tested on the project's hosts before landing. Exercise the real production source in addition to the deterministic mock.

| Target | Proposed adapter |
| --- | --- |
| Interpreter | Call `os.urandom(length)` and copy the returned bytes into the already checked view, as existing file reads do in `crank_lang/interpreter/runtime.py`. Check the returned length and translate exceptions. Bounded Python host scratch may be needed for this operation, as with `os.read`. Account for this scratch in the host adapter. [Python os.urandom](https://docs.python.org/3.14/library/os.html#os.urandom). |
| Linux native | Use `getrandom` with flags zero. Retry an interrupted call, advance on positive short reads and fail on zero progress or other errors. Map explicit denial and unsupported syscall separately. The initial call may block until the host source is ready. This slice uses synchronous calls. [Linux getrandom(2)](https://man7.org/linux/man-pages/man2/getrandom.2.html). |
| macOS native | Use `getentropy` from `<sys/random.h>`, subdividing the bounded request into at most 256-byte calls. Check every status and propagate the first failure. No separate RNG handle or pseudo-file is needed. [Apple XNU getentropy manual](https://github.com/apple-oss-distributions/xnu/blob/main/bsd/man/man2/getentropy.2). |
| Windows native | Use `BCryptGenRandom` with the system-preferred RNG flag and null algorithm handle, checking each returned `NTSTATUS`. Requests fit `ULONG`. Link `bcrypt` only for reachable entropy, via the native target/build and emitted-C recipe boundary. Verify the SDK declarations, lld-link command, import table and status mappings on the runner. [Microsoft BCryptGenRandom](https://learn.microsoft.com/en-us/windows/win32/api/Bcrypt/nf-bcrypt-bcryptgenrandom). |
| Private core Wasm (Clang and Direct) | Propose `env.random_fill(i32 pointer, i32 length) -> i32`, unsigned offsets/counts, with the same chunk/status contract. Clang emits the dedicated import declaration. Direct uses its reachable import selection and mutable-view lowering. The shared JS host `runtime/js/wasm-runtime.mjs` delegates only to an explicit optional synchronous `io.randomFill(view)` callback. An absent callback returns `Unavailable`. |
| Node host | The Node CLI, test, differential and benchmark runners may grant `io.randomFill` using the pinned Node runtime's `globalThis.crypto.getRandomValues` on a `Uint8Array` of at most 65,536 bytes. Access the provider only when called, so no additional module load or RNG setup occurs on programs without entropy. Return `Unavailable` if the provider is absent. Explicit host denials and other throws translate to the agreed failure codes. Share the provider across those runner entry points. Keep global crypto access in the Node adapter so the generic `instantiate` helper requires explicit authority. [Node 24.11.1 Web Crypto](https://nodejs.org/download/release/v24.11.1/docs/api/webcrypto.html#cryptogetrandomvaluestypedarray), [Node globals](https://nodejs.org/download/release/v24.11.1/docs/api/globals.html#crypto). |
| WASI preview 1, both Wasm backends | Import `wasi_snapshot_preview1.random_get(i32 pointer, i32 length) -> i32` only when needed. The success errno maps to a complete fill. Map explicit permission/unavailable statuses to the private ABI and other errors to `Failed`. Clang's C adapter and Direct's generated wrapper use the same mapping. Include it in `SERVED` and the private-to-WASI replacement checks. The upstream C binding confirms the signature. Verify exact status values against the preview 1 definitions and Wasmtime 51 when implementing. [Upstream wasi-libc binding](https://github.com/WebAssembly/wasi-libc/blob/main/libc-bottom-half/sources/__wasilibc_real.c). |

For core Wasm, a raw ABI request outside memory or over the chunk limit is a
contract violation and must trap before the callback receives a view. Check
the entire range in current memory without wrapping addition. Follow the
existing `instantiate` synchronous callback rules. Take a fresh view at
each call, forbid retaining it, memory growth, mutation outside its range
and re-entry. Validate returned statuses using the existing host status checks (a signed
i32, synchronous result). Promise results and malformed statuses are host
contract violations. An integer outside the proposed status set maps to
`Failed`. Provider exceptions must be translated by the adapter; an
unhandled embedder exception remains a host contract violation. The embedder is responsible for a real provider. A host that reports
success without filling bytes violates the contract.

Initially leave browser workers and custom embedders without a provider
unless they explicitly grant one. Node's published adapter may opt in as
above. Existing `--component` emits a component with no host imports. A
component needing random remains outside this preview 1 slice until an
approved component-host contract exists. WASI 0.2 is Phase D. The new adapter
must be replaceable by that interface without changing the public fill API.

## 6. Deterministic validation and future real-host checks

One test fixture exercises a fixed expected sequence of requested bytes
through the public fill call. A fake provider is injected only by the test
harness, never by a source-level or production environment switch. This
allows all four backends to agree even though a real provider is
nondeterministic.

- For the interpreter, inject or patch the OS-source boundary in a test instance,
  as the existing `monotonic_ns` hook permits for time tests. Cover exact
  bytes, failures and absence.
- For native, compile the unchanged public wrapper and generated program with
  a fixture-only substitute for the dedicated provider in the C runtime
  header. Separately test OS-adapter short-read and interrupted-call
  handling with a test double where the OS API supports those outcomes.
  Link normal release/debug smoke executables on each actual native runner
  to verify the real dependency and call path.
- For Clang and Direct Wasm, instantiate their actual emitted modules with a test
  `io.randomFill` callback returning the same bytes and scripted failures as
  the interpreter/native double. Assert their import inventory and validate
  out-of-bounds and oversized raw ABI requests never call the provider.
  Exercise invalid status types, asynchronous callbacks and unknown integer
  statuses as well.
- For WASI, test both generated adapters using a fixture-defined `random_get`
  implementation under a custom host, with deterministic outputs and errno
  cases. Use the existing `scripts/check_wasmtime.py` infrastructure for
  actual Wasmtime 51 smoke coverage. Verify no private `env.random_fill`
  import survives `--wasi`.
- Test lengths 0, 1, 65,535, 65,536 and 65,537, an unaligned interior mutable
  slice, and a failed later chunk. Check exact bytes on success and untouched
  canaries before and after each request. On failure check the status and
  canaries because the requested destination has unspecified contents. The fake
  provider call log proves empty/denied requests make no call and a failed
  chunk stops the loop. A provider returning short data or zero progress
  cannot produce success or an infinite loop.
- Cover the capability diagnostics in §2, raw intrinsic use outside core,
  wrong argument modes, read-only and overlapping live views. Test missing
  `random` permission in a non-test entry and a limited library, including
  calls through function values and callbacks and the existing library
  ownership rules. Test effect reports and rejection of reachable entropy
  under a freestanding build. Verify that fills stay on the caller.
- To establish zero unused cost, compare to the base compiler for representative no-Host,
  host-using non-entropy, freestanding seeded-generator and existing random
  workload builds. Compare emitted code, Wasm imports, native link inputs,
  runtime dependencies and count-gate rows. A change to source pins after
  editing `core:random` is expected even for seeded-only users. Run the
  existing deterministic random tests with their unchanged oracles.

Real-host smoke tests should check that the host returns success on valid
requests of the required size, with canaries intact, and that expected
typed failures propagate. Limit the assertions to success, requested length, boundary integrity and
typed failures. Where a host denies access, exercise that explicit policy
using its actual provider. Actual Linux, macOS, Windows, Node and
Wasmtime validation is needed before release. Existing Windows native-test
runner limitations must be recorded. Executable smoke tests are an
independent route to the native provider.

Register a bounded library workload with the existing
`tools/bench/bench_changed.py` program count gate. It can repeatedly fill a
fixed-size buffer and output only verified successful byte counts, independent
of random values. Use a
deterministic host double for repeatable differential expected bytes,
separate from any measured production-host path. Preserve the deterministic
random generator workload and gate thresholds. Record the new workload
baseline (the base compiler cannot build it).
Provider/system-call costs and variable host timing require separate
measurement from guest counts.

## 7. Decisions before implementation

1. Dedicated `host.random` field or derived leaf preserving the root layout.
   The recommendation is B in §2. Approve token and permission names and
   the derivation rule.
2. Typed failure names, zero-length behavior, unspecified destination on
   host failure, and bounded request size as proposed in §3.
3. Approve explicit opt-in for JS hosts, leaving the browser worker without
   a provider for now, and the native dependency strategy for Windows and
   external emitted C.
4. Confirm deterministic test seam and host failure mapping. Actual host
   smoke and unused-cost evidence decide readiness for release.

After these decisions, update SPEC.md, the host ABI and reference material
with the implementation. Update permission reporting/fixes and the relevant
ABI and effect registry tests in the same change. Preserve Phase A's deferral
and the existing four-backend differential, platform and count-gate
requirements.
