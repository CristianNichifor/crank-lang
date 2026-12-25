# Memory design: allocators, bounds, profiles and failure

Status: built.

- Built: steps 1 to 5: explicit allocators (SPEC.md "Borrowed allocator authority"),
  `--memory-limit` on all backends (SPEC.md "Memory limit"), the `bounded` and `freestanding`
  profiles with their evidence file (SPEC.md "Resource profiles"), and `IO` over real streams
  (SPEC.md "Host capability tokens").
- Not built: step 6, a proof that a reserve covers a push. It waits for a program with a measured
  gain.

Decided 2026-12-10. It is the single design authority for memory and consolidates the documents
listed under [Superseded documents](#superseded-documents).

Citation rule: every statement about current behaviour cites `file:line` in
this repository on this branch, which is `origin/dev` (8578ae9) plus the
status notes added to the five superseded documents. Citations of work that is not on
`dev` name the revision first (`4330743:SPEC.md:896`). A statement
without a citation is a decision or a plan, not a description of what exists.

## Decisions in one page

| # | Decision |
| --- | --- |
| D1 | `base:` holds the allocator primitives that need no OS: the `Allocator` authority, fixed-region `Arena`, `Buffer`, `Slab`/`Id`, slices, `E!T`, and a pool over an explicit allocator. |
| D2 | The system heap and the hosted `arena(mut heap, bytes)` are `core:mem`: they need a host or a libc, so `base:` never names them. |
| D3 | Allocators are explicit arguments, spelled `allocator: mut Allocator`. There is no implicit allocator context and none will be added through `using`. |
| D4 | A resource profile is chosen at build time. It fixes which providers a program may reach and the memory bound. It never changes which domain releases a live block. |
| D5 | Three profiles: `hosted`, `bounded`, `freestanding`. One user-facing bound option, `--memory-limit <bytes with units>`, on every backend; `--wasm-memory-pages` stays as an alias. |
| D6 | One failure rule: every fallible operation returns `E!T` and is handled with `try` (or `catch`) at the line where it can fail. There is no sticky or deferred failure state and no verify call. Allocation failure never traps and never aborts. |
| D7 | Speed comes from three things, not from deferring failure: a reserve the program states in source, compiler proofs that remove checks the reserve or a brand already covers, and cheap result returns. |
| D8 | Phase 2 exits on the eight checks under [Phase 2 exit criteria](#phase-2-exit-criteria). |

## What exists today

### Providers and the system heap

- `buffer`, `buffer.fill`, `buffer.reserve`, `clone`, `slab_reserve`,
  `byte_builder.with_capacity`, `read_stdin` and `arena` name their allocator (D3), as do
  all library constructors; none falls back to the system heap. The system heap has process
  or Wasm-instance lifetime.
- Native C calls `malloc` (`runtime/c/c_runtime.h:171`). Clang Wasm keeps a free list
  of `{size, next, free}` blocks over linear memory (`runtime/c/c_runtime.h:123`).
  Direct Wasm has its own allocator and grows memory when no block fits
  (`crank_lang/backends/direct_wasm/wasm_allocator.py:78`). The interpreter keeps its own arena slot table
  (`crank_lang/interpreter/runtime.py:221`).
- One request is capped at 64 MiB on every backend (`runtime/c/c_runtime.h:119`,
  `crank_lang/backends/direct_wasm/wasm_allocator.py:5`, `crank_lang/interpreter/runtime.py:704`). The cap is per request, not a
  total (`docs/reference/resource-profiles.md:11`).
- `Arena`, `Allocator`, `SystemAllocator` and `NativeAllocator` are
  builtin types (`crank_lang/frontend/frontend.py:234`); the four form the closed provider set
  (`crank_lang/frontend/frontend.py:252`).
- `arena(mut heap, bytes)` takes its backing from the system allocator it is given
  (`runtime/c/c_arena_runtime.h:93`). `arena_from_slice(mut backing)` borrows a local
  `[N]u8` and allocates nothing (`crank_lang/frontend/frontend.py:1690`,
  `runtime/c/c_arena_runtime.h:102`, `docs/reference/fixed-regions.md:5`).
- A carve charges a 16-byte header plus the payload rounded to 16 bytes
  (`SPEC.md:810`, `crank_lang/interpreter/runtime.py:726`). An instance has eight arena slots
  (`runtime/c/c_arena_runtime.h:17`, `crank_lang/interpreter/runtime.py:705`, `SPEC.md:824`).
- Growth and release follow the block's original domain, not the allocator
  in scope (`SPEC.md:812`, `docs/reference/allocator-authority.md:19`). The buffer
  descriptor has no allocator field (`docs/reference/allocator-authority.md:19`).
- Header tags route live blocks only. Lifetime safety comes from static
  provenance (`SPEC.md:826`, `crank_lang/semantics/arena_provenance.py:1`), and reset is checked
  against the emitted cleanup schedule (`SPEC.md:816`).

### Explicit authority

- `Allocator` is admitted only as a mutable formal; a direct mutable
  `Arena`, `SystemAllocator` or forwarded `Allocator` supplies it
  (`SPEC.md:837`). The checker requires `mut` and a direct name
  (`crank_lang/frontend/frontend.py:1669`, `crank_lang/frontend/frontend.py:1889`).
- `system_allocator()` takes no arguments and returns the opaque system
  authority (`crank_lang/frontend/frontend.py:1662`).
- `native_allocator` needs lexical `unsafe` and a declared descriptor
  (`crank_lang/frontend/frontend.py:1657`).
- Core library entry points already take the authority as an argument:
  `core/owned_list.crk:81`, `core/map.crk:288`, `core/key_map.crk:233`,
  `core/set.crk:64`.
- There is no ambient routing: no `using` allocator, no vtable, no user
  deallocator ABI (`docs/reference/allocator-authority.md:25`).
- The language does have one implicit mechanism: `using C` passes a context
  by hidden pointer (`SPEC.md:514`), and `IO` is a builtin empty context
  (`SPEC.md:517`, `crank_lang/frontend/frontend.py:1097`) that `read_stdin` and `write_stdout`
  require (`crank_lang/frontend/frontend.py:1720`).

### Profiles and bounds

- `--profile` accepts `hosted` (default) and `freestanding` (`crank.py:213`,
  `crank_lang/backends/shared/resource_profile.py:12`). Freestanding requires the Wasm target
  (`crank_lang/backends/shared/resource_profile.py:27`).
- Freestanding rejects reachable default-heap and hosted-arena allocation
  (`crank_lang/backends/shared/resource_profile.py:14`) and host calls including `print`
  (`crank_lang/backends/shared/resource_profile.py:18`); fixed-region allocation is admitted when every
  reachable allocation comes from a fixed local region
  (`docs/reference/freestanding.md:21`). The emitted module is checked for no imports
  and no `memory.grow` (`crank_lang/backends/shared/resource_profile.py:325`).
- `--wasm-memory-pages N` (2 to 65,536, Wasm only: `crank.py:215`,
  `crank_lang/backends/shared/resource_profile.py:36`) makes initial and maximum memory equal
  (`crank_lang/backends/c/backend.py:1786`, `crank_lang/backends/direct_wasm/direct_wasm.py:288`), verified on the binary
  (`crank_lang/backends/shared/resource_profile.py:361`) and recorded in `module.memory.json`
  (`crank_lang/backends/shared/resource_profile.py:20`).
- Native builds have no memory bound: `uni_allocate` checks only the
  per-request cap before `malloc` (`runtime/c/c_runtime.h:170`).

### Failure

- Allocating operations return `E!T` (for example `buffer.reserve`,
  `crank_lang/frontend/frontend.py:1682`); ignoring an error value is rejected (`SPEC.md:506`). Failed growth leaves the old contents,
  descriptor and bump position unchanged (`docs/reference/arenas.md:62`).
- Language errors unwind and release owners. Traps do not unwind and give no
  reclamation guarantee (`docs/reference/arenas.md:77`).
- Result returns are already cheap: error results travel in registers on
  native and as a returned flag on Wasm (#71, 17fa009; #72, 577037e).
- A sticky `Buffer` prototype exists only on `feat/sticky-verify` (4330743,
  behind `UNI_STICKY_VERIFY=1`, `4330743:SPEC.md:900`). It is not adopted;
  see [D6, D7](#d6-d7-one-failure-rule).

### Stale text found while consolidating

`SPEC.md:524` says there is no user allocator interface yet. `SPEC.md:835`
specifies one. The sentence at line 524 is stale; it is not edited here
because six branches that touch `SPEC.md` are queued.

## D1, D2: where the primitives live

Owner decision (2026-12-10): three collections. `base:` is the freestanding
runtime with no OS. `core:` is the standard library built on `base:`.
`vendor:` holds audited, content-pinned C and Wasm wrappers. The test for
`base:` is mechanical: **a module belongs in `base:` only if it builds under
the freestanding profile.**

| Primitive | Collection | Reason |
| --- | --- | --- |
| `Allocator` (borrowed authority) | `base:` | A type and a calling rule; no storage of its own |
| `buffer`, `buffer.fill`, `buffer.reserve`, `clone`, `slab_reserve`, `byte_builder.with_capacity` | `base:` | Work with any provider, including a fixed region |
| `Arena`, `arena_from_slice`, `arena_remaining`, `arena_reset` | `base:` | Fixed backing needs no heap (`docs/reference/fixed-regions.md:5`) |
| `Buffer`, `ByteBuilder`, slices, `E!T`, `Slab`/`Id` when merged | `base:` | Storage shapes; their fresh storage comes from the authority passed in |
| Pool, FixedBuffer | `base:pool`, `base:fixed_buffers` | Their storage comes from the allocator passed in |
| `allocator_of(mut owner)` | `base:` | The allocator of an existing block; it opens no new source of storage |
| `system_allocator()`, `SystemAllocator` | `core:mem` | `malloc` on native, `memory.grow` on Wasm |
| `arena(mut heap, bytes)` | `core:mem` | Its backing is a system allocation (`runtime/c/c_arena_runtime.h:93`) |
| `native_allocator`, `NativeAllocator` | `vendor:` wrappers only, when one ships | Needs `unsafe` and a C descriptor (`crank_lang/frontend/frontend.py:1657`) |

Module rules that bear on this design (owner decisions, 2026-12-10; none is
implemented):

- A file is a module and stays the unit of checking and caching. Folders are
  namespaces in the import path: `import "core:collections/map"` binds `map`.
- An optional directory module may re-export its files' names.
- Imports are qualified by default: `import "core:fs"` binds `fs`, used as
  `fs.read_file(...)`. Today imports are selective,
  `import module.path.{name}` (`SPEC.md:53`).
- Calls are qualified: `mem.system_allocator()`, `slab.push(...)`. There is
  no `value.method()` call syntax.
- Names are private by default. The visibility keyword becomes `pub`; today
  it is `export` (`crank_lang/frontend/modules.py:224`), kept as a temporary synonym during the
  migration (`docs/reference/collections.md`).
  `pub(package)` makes a name visible to its package, the directory, and
  generalizes today's `pub(package)` (`SPEC.md:530`).
- Collection roots (`base:`, `core:`, `vendor:`, and any named root) are
  set on the command line or in the build configuration. There is no
  package registry.
- There is no implicit allocator context. Allocators and capabilities are
  explicit arguments (D3).
- `vendor:` is defined with its pinning format, but no binding ships until a
  real program needs one. Nothing in this design depends on a vendor module.

Rules for new code (existing `core/*.crk` files do not move):

1. A module written for `base:` calls no default-domain constructor and no
   `system_allocator()`. Fresh storage comes only from an
   `allocator: mut Allocator` parameter or an `Arena` it was given.
2. A `core:` container module exports the allocator-taking function as its
   primary form. A form without an allocator may exist only as a one-line
   wrapper that creates `system_allocator()` and calls the primary form.
3. A `vendor:` wrapper, when one ships, accepts `allocator: mut Allocator` for every buffer
   it returns, so foreign allocations stay behind the wrapper.

Mapping of today's files, for planning only:

| File today | Target |
| --- | --- |
| `core/pool.crk` | `base:pool`; rule 1 holds |
| `core/owned_list.crk`, `core/map.crk`, `core/key_map.crk`, `core/set.crk`, `core/key_set.crk` | `core:collections/<name>`, for example `core:collections/map`; their `_in` functions already satisfy rule 2 |
| `core/text.crk`, `core/utf8.crk` | `core:text` |
| `core/bytes.crk`, `core/byte_builder.crk` | `core:bytes` |
| `core/io.crk` | `core:io` |

## D3: explicit allocator arguments

- The only way to choose where fresh storage comes from is an argument of
  type `mut Allocator`, `mut Arena` or `mut SystemAllocator`. This is what
  the checker enforces today (`crank_lang/frontend/frontend.py:1673`).
- No allocator travels through `using`. The existing context mechanism
  (`SPEC.md:514`) stays for user contexts and is not extended to allocation.
  A context cannot own a buffer today (`SPEC.md:516`); that restriction
  stays, so a context cannot smuggle an arena either.
- Naming in new code: the parameter is called `allocator`, it is the first
  value parameter after `comptime` type parameters, and the function keeps
  the `_in` suffix only while a wrapper without an allocator exists beside
  it. Existing parameter names (`a`, `space`) are not renamed now.
- The argument selects **fresh** storage only. Growth and release keep
  following the block's own domain (`SPEC.md:812`). So passing a different
  allocator later cannot move or free existing storage.
- Authority cannot be copied, returned, stored, compared or deferred
  (`SPEC.md:842`). This stays: an allocator is a borrowed right, not a value.

- The storage builtins follow the same order: types, the allocator, then
  values, as in `buffer(T, mut allocator, length)` and
  `clone(mut allocator, value)`. None has a form without an allocator.

Cost when unused: a program that names only the system heap calls it directly
and keeps the code it had before the argument existed. The claim is checked by artifact comparison, as
`docs/reference/arenas.md:84` already requires.

## D4, D5: resource profiles

A profile answers three questions at build time and records the answers as
artifact evidence.

| Profile | System provider | Memory bound | Host calls | Targets |
| --- | --- | --- | --- | --- |
| `hosted` (default) | process heap or growable instance memory | none, 64 MiB per request | all granted capabilities | all |
| `bounded` | the same allocator, with a fixed total | `--memory-limit <bytes with units>`, required | all granted capabilities | all |
| `freestanding` | none; reachable `core:mem` use is rejected | the fixed regions declared in source, plus fixed linear memory | none | Wasm today |

How a profile selects the allocator. Source code never switches on the
profile. It asks for an authority (`system_allocator()`, an `Arena`, or a
parameter) and the profile decides whether that request is allowed and what
stands behind it:

1. **Validation.** The compiler computes the providers reachable from the
   entry points. `freestanding` rejects any system or hosted-arena source,
   which is what `crank_lang/backends/shared/resource_profile.py:44` does today.
2. **Binding.** The system provider is bound once per program or instance.
   Under `bounded` it is the same allocator with a hard total.
3. **Evidence.** The build writes the profile, the bound and the artifact
   hash, extending `module.profile.json` and `module.memory.json`
   (`crank_lang/backends/shared/resource_profile.py:19`).

How the bound is enforced:

| Backend | Mechanism | State |
| --- | --- | --- |
| Clang Wasm, Direct Wasm | initial pages = maximum pages | exists (`crank_lang/backends/c/backend.py:1786`, `crank_lang/backends/direct_wasm/direct_wasm.py:288`) |
| Native C | live-byte counter in `uni_allocate` and its release; a request that would pass the limit returns null, which is already "allocation failed" | exists; compiled only under `--memory-limit` (`crank_lang/backends/c/c_memory_limit.py`) |
| Interpreter | the same counter on its allocation model | exists (`crank_lang/interpreter/runtime.py`) |

`--memory-limit` is the one user-facing bound option (owner decision,
2026-12-10). It takes a byte count with units, for example
`--memory-limit 64MiB`, on every backend. On Wasm it rounds up to whole
64 KiB pages and means what `--wasm-memory-pages` means today; the page
option stays as an alias, and giving both with different values is an error. On Wasm the bound covers static data, stack and heap, because it is
the whole linear memory. On native it covers heap payload bytes only; stack
and static data are outside it, and the evidence file says so. Thresholds
need not match across backends (`docs/reference/bounded-memory.md:26`); each backend is
tested against its own stated budget.

What a profile never does: it does not change which domain releases a live
block, and constructing a marker in source never grants a host right
(`docs/reference/resource-profiles.md:27`).

Profiles are selected on the command line or in the build configuration,
next to the named collection roots. No profile is read from the environment.

## D6, D7: one failure rule

Owner decision (2026-12-10): one failure rule. Every fallible operation
returns `E!T` and is handled with `try` or `catch` at the line where it can
fail.

| Operation | Form |
| --- | --- |
| Create storage: `arena`, `arena_from_slice`, `buffer`, `buffer.reserve`, `buffer.fill`, `clone`, `slab_reserve`, every library constructor | `E!T`, `try` at the call |
| Append to an existing container: `buffer.push`, ByteBuilder appends, `slab_push`, map and set insert | `E!T`, `try` at the call |
| Trap (bounds, overflow, stale arena token) | no unwinding; the instance is not reused, unchanged (`docs/reference/arenas.md:77`) |

- Allocation failure is an ordinary error value. It never traps and never
  aborts the process. Ignoring an error value is rejected (`SPEC.md:506`).
- A failed operation leaves the container's contents, length and domain
  position unchanged (`docs/reference/arenas.md:62`).
- There is no sticky or deferred failure state, no verify call, no
  verified/unverified typestate and no relaxed trap. A reader sees every
  place a program can fail.

### Where the speed comes from

1. **Visible reserve.** The program states its capacity in source, as
   `try slab_reserve(Node, mut allocator, n)`, so later pushes fall on the fast path of the
   capacity compare.
2. **Compiler proofs.** A proof removes a check the program has already paid
   for: the slab brand proof drops the index check
   (`origin/feat/slab-language`, 1bc3c16), and range proofs drop Wasm checks
   (#74, 2b9d1fd). A push whose capacity a visible reserve covers is the same
   kind of proof; it is built only when a measurement shows a gain.
3. **Cheap result returns.** `try` on a returned error costs a register or
   flag test, not a memory round trip (#71, 17fa009; #72, 577037e).

### Evidence (perf/slab-reserve-proof, d70cb4f)

Binary-trees over `Slab(Node)`, executed instructions. Native: user-space
`perf_event_open` count, one run, depth 17. Clang and Direct Wasm:
`wasm_instruction_profile` executed total, depth 14. Method and base
(`origin/feat/slab-language` 6a00cd6) are recorded in
`d70cb4f:benchmarks/programs/reserve-proof-proto/counts.json:2`.

| Program | Native | Clang Wasm | Direct Wasm |
| --- | --- | --- | --- |
| Official `main.crk`, every push `try` | 1,495.8M (`counts.json:10`) | 334.2M (`counts.json:60`) | 422.3M (`counts.json:92`) |
| Sticky `slab_push` prototype, hand-edited C | 1,376.8M (`51f2e28:benchmarks/programs/sticky-slab-proto/counts.json:18`) | not measured | not measured |
| `main_pair.crk`: a parent pushes both children, every push `try` | 1,254.2M (`counts.json:38`) | 311.6M (`counts.json:100`) | 406.7M (`counts.json:116`) |
| `main_pair.crk` with the second push proven by a reserve of two, hand-edited | 1,254.2M (`counts.json:45`) | 305.2M (`counts.json:108`) | not measured |
| C `-O3` | 1,266.3M (`counts.json:52`) | | |

`counts.json` above is
`d70cb4f:benchmarks/programs/reserve-proof-proto/counts.json`. The program
source is `d70cb4f:benchmarks/programs/reserve-proof-proto/main_pair.crk:12`.

Reading:

- With every push checked by `try`, restructuring the program cuts native
  instructions 16.1% (1,495.8M to 1,254.2M), below C `-O3` and 8.9% below
  the sticky prototype. Deferring failure is not needed for speed.
- Proving the second push from a reserve of two changes native by 23
  instructions and Clang Wasm by 2.1% (311.6M to 305.2M), so that compiler
  proof is not built now.
- The sticky prototype also needed a typestate, a new diagnostic family and a
  relaxed store trap (`4330743:SPEC.md:914`, `4330743:SPEC.md:970`). With
  no speed left to buy, that cost is not taken.

Reproduce: the build and patch commands are in the docstrings of
`d70cb4f:benchmarks/programs/reserve-proof-proto/patch.py:1` and
`d70cb4f:benchmarks/programs/reserve-proof-proto/patch_pair.py:1`; the Wasm
counts come from `d70cb4f:benchmarks/programs/reserve-proof-proto/wasm_counts.py`.

## Phase 2 exit criteria

`ROADMAP.md:64` sets the exit: allocator and memory bounds selectable per
profile, and `IO {}` a real capability. The original entry criterion was the
performance close-out (`ROADMAP.md:44` at the time). Phase 2 is now met;
[the current roadmap](../../ROADMAP.md#phases-ahead) places dedicated optimization
after portability (2026-12-18). The standing rule applies to each item: a benchmark under
the count gate, differential tests on four backends, no cost when unused
(`ROADMAP.md:57`).

Phase 2 is done when all of these hold:

1. `--profile hosted|bounded|freestanding` is accepted on every target that
   supports the profile, and an unsupported pair is rejected with a
   diagnostic, never built as hosted.
2. `--memory-limit` bounds native, Clang Wasm, Direct Wasm and the
   interpreter. `examples/bounded-memory.crk` returns its expected results
   on all four under one stated budget each.
3. Exhaustion tests cover exact fit, fragmentation, growth, clone with the
   source intact, and cleanup back to zero live allocations, per backend.
4. The profile evidence file names the profile, provider set, bound and
   artifact hash for every bounded or freestanding build.
5. A program with no authority and no bound produces byte-identical
   `module.c` and `module.wasm` before and after the work.
6. Every new `base:` module builds under `freestanding`; a test fails the
   build if one reaches `core:mem`.
7. `IO` stops being an empty marker (`SPEC.md:517`): a program can read and
   write only through a capability the profile granted, and a missing grant
   is a compile-time rejection under `freestanding` and a language error in
   a hosted embedding. Its design belongs with the host ABI document; this
   document only fixes that the capability is explicit and is not an
   allocator.
8. `tools/bench/bench_changed.py --max-count-increase 1` shows no regression on the
   benchmark programs for the default profile.

Not required for exit: a reserve-covers-push proof, a native freestanding
target, a total-memory proof that includes stack depth.

## Order of work

| Step | Content | Depends on |
| --- | --- | --- |
| 1 | `bounded` profile name and `--memory-limit <bytes with units>` on Wasm, with `--wasm-memory-pages` as its alias | nothing |
| 2 | Native and interpreter live-byte limit; exhaustion fixtures | 1 |
| 3 | Evidence file fields; byte-identity test for the default profile | 1 |
| 4 | `base:pool` over `allocator: mut Allocator`; freestanding build test: done | collections landing |
| 5 | `IO` capability | host ABI design |
| 6 | Reserve-covers-push proof, only if a program shows a measured gain under `tools/bench/bench_changed.py --max-count-increase 1` | a measured candidate |

## Risks and open points

- **Native bound is heap-only.** It is weaker than the Wasm bound. The
  evidence file must state the scope so the two are not read as equal.
- **Eight arena slots** (`runtime/c/c_arena_runtime.h:17`) is a fixed table. A library
  stack that nests arenas can exhaust it; the error is "allocation failed"
  (`docs/reference/arenas.md:20`). Raising it changes the token layout
  (`docs/reference/arenas.md:67`) and is out of scope here.
- **Fixed regions live on the stack** (`docs/reference/fixed-regions.md:13`), so a
  freestanding memory bound depends on stack size, which no profile proves
  (`docs/reference/bounded-memory.md:31`).
- **`try` on every push is visible noise** in tight loops. The answer is a
  stated reserve plus a proof, not a deferred state; the d70cb4f numbers show
  the checked form already beats C `-O3` on binary-trees natively. Other
  programs are not measured yet (estimate: similar where the reserve is
  stated up front).

## Superseded documents

| Document | Status after this one |
| --- | --- |
| `docs/design/allocation-domains-design.md` | Superseded. Its first slice is implemented (`docs/reference/arenas.md:5`); its proof obligations remain the reference for the analysis. |
| `docs/reference/resource-profiles.md` | Superseded. Its proposed stages are replaced by D4 and D5. |
| `docs/reference/allocator-authority.md` | Reference for the implemented API. Design decisions are here (D1 to D3). |
| `docs/reference/bounded-memory.md` | Reference for the Wasm page budget. The bound option and profile are decided here (D5). |
| `docs/reference/arenas.md` | Reference for the implemented arena API and limits. Placement and failure model are decided here. |
| The sticky allocation design (never reached `dev`) | Rejected by D6. `feat/sticky-verify` and `perf/sticky-slab-proto` are not merged; their counts stay as evidence. |
