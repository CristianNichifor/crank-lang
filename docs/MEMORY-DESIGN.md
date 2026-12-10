# Memory design: allocators, bounds, profiles and failure

Status: decided design, 2026-12-10. No compiler code changes with this
document. It is the single design authority for phase 2 memory work and
consolidates the documents listed under [Superseded documents](#superseded-documents).

Citation rule: every statement about current behaviour cites `file:line` in
this repository on this branch, which is `origin/dev` (8578ae9) plus the
status notes added to the five superseded documents. Citations of work that is not on
`dev` name the revision first (`4330743:SPEC.md:896`). A statement
without a citation is a decision or a plan, not a description of what exists.

## Decisions in one page

| # | Decision |
| --- | --- |
| D1 | `base:` holds the allocator primitives that need no OS: the `Allocator` authority, fixed-region `Arena`, `Buffer`, `Slab`/`Id`, slices, `!T`, and a pool over an explicit allocator. |
| D2 | The system heap and the hosted `arena(bytes)` are `core:mem`: they need a host or a libc, so `base:` never names them. |
| D3 | Allocators are explicit arguments, spelled `allocator: mut Allocator`. There is no implicit allocator context and none will be added through `using`. |
| D4 | A resource profile is chosen at build time. It fixes which providers a program may reach and the memory bound. It never changes which domain releases a live block. |
| D5 | Three profiles: `hosted`, `bounded`, `freestanding`. One bound option, `--memory-limit`, replaces the Wasm-only page option as the user-facing spelling. |
| D6 | Failure model: creating storage returns `!T` and is handled with `try`. Appending to an existing container is sticky and is checked once with a qualified verify call (`Verify.verify(b)`, `slab.verify(s)`). Allocation failure never traps and never aborts. |
| D7 | Sticky verify stays behind its flag until its slice 3 gate is met on all four backends. It is not a phase 2 exit criterion. |
| D8 | Phase 2 exits on the eight checks under [Phase 2 exit criteria](#phase-2-exit-criteria). |

## What exists today

### Providers and the default domain

- The default domain is implicit. `buffer`, `buffer_fill`, `buffer_reserve`
  and `clone` allocate from an allocator with process or Wasm-instance
  lifetime (`SPEC.md:520`).
- Native C calls `malloc` (`c_runtime.h:171`). Clang Wasm keeps a free list
  of `{size, next, free}` blocks over linear memory (`c_runtime.h:123`).
  Direct Wasm has its own allocator and grows memory when no block fits
  (`wasm_allocator.py:78`). The interpreter keeps its own arena slot table
  (`runtime.py:221`).
- One request is capped at 64 MiB on every backend (`c_runtime.h:119`,
  `wasm_allocator.py:5`, `runtime.py:704`). The cap is per request, not a
  total (`docs/RESOURCE-PROFILES.md:11`).
- `Arena`, `Allocator`, `SystemAllocator` and `NativeAllocator` are
  builtin types (`frontend.py:234`); the four form the closed provider set
  (`frontend.py:252`).
- `arena(bytes)` takes its backing from the default allocator
  (`c_arena_runtime.h:93`). `arena_from_slice(mut backing)` borrows a local
  `[N]u8` and allocates nothing (`frontend.py:1690`,
  `c_arena_runtime.h:102`, `docs/FIXED-REGIONS.md:5`).
- A carve charges a 16-byte header plus the payload rounded to 16 bytes
  (`SPEC.md:810`, `runtime.py:726`). An instance has eight arena slots
  (`c_arena_runtime.h:17`, `runtime.py:705`, `SPEC.md:824`).
- Growth and release follow the block's original domain, not the allocator
  in scope (`SPEC.md:812`, `docs/ALLOCATOR-AUTHORITY.md:19`). The buffer
  descriptor has no allocator field (`docs/ALLOCATOR-AUTHORITY.md:19`).
- Header tags route live blocks only. Lifetime safety comes from static
  provenance (`SPEC.md:826`, `arena_provenance.py:1`), and reset is checked
  against the emitted cleanup schedule (`SPEC.md:816`).

### Explicit authority

- `Allocator` is admitted only as a mutable formal; a direct mutable
  `Arena`, `SystemAllocator` or forwarded `Allocator` supplies it
  (`SPEC.md:837`). The checker requires `mut` and a direct name
  (`frontend.py:1669`, `frontend.py:1889`).
- `system_allocator()` takes no arguments and returns the opaque system
  authority (`frontend.py:1662`).
- `native_allocator` needs lexical `unsafe` and a declared descriptor
  (`frontend.py:1657`).
- Core library entry points already take the authority as an argument:
  `core/owned_list.uni:61`, `core/map.uni:268`, `core/key_map.uni:211`,
  `core/set.uni:47`, `core/arena_text.uni:7`, `core/arena_bytebuf.uni:5`.
- There is no ambient routing: no `using` allocator, no vtable, no user
  deallocator ABI (`docs/ALLOCATOR-AUTHORITY.md:25`).
- The language does have one implicit mechanism: `using C` passes a context
  by hidden pointer (`SPEC.md:514`), and `IO` is a builtin empty context
  (`SPEC.md:517`, `frontend.py:1097`) that `read_stdin` and `write_stdout`
  require (`frontend.py:1720`).

### Profiles and bounds

- `--profile` accepts `hosted` (default) and `freestanding` (`uni.py:213`,
  `resource_profile.py:12`). Freestanding requires the Wasm target
  (`resource_profile.py:27`).
- Freestanding rejects reachable default-heap and hosted-arena allocation
  (`resource_profile.py:14`) and host calls including `print`
  (`resource_profile.py:18`); fixed-region allocation is admitted when every
  reachable allocation comes from a fixed local region
  (`docs/FREESTANDING.md:21`). The emitted module is checked for no imports
  and no `memory.grow` (`resource_profile.py:325`).
- `--wasm-memory-pages N` (2 to 65,536, Wasm only: `uni.py:215`,
  `resource_profile.py:36`) makes initial and maximum memory equal
  (`backend.py:1786`, `direct_wasm.py:288`), verified on the binary
  (`resource_profile.py:361`) and recorded in `module.memory.json`
  (`resource_profile.py:20`).
- Native builds have no memory bound: `uni_allocate` checks only the
  per-request cap before `malloc` (`c_runtime.h:170`).

### Failure

- Allocating operations return `!T` (for example `allocator_reserve`,
  `frontend.py:1682`); ignoring an error value is rejected (`SPEC.md:506`). Failed growth leaves the old contents,
  descriptor and bump position unchanged (`docs/ARENAS.md:62`).
- Language errors unwind and release owners. Traps do not unwind and give no
  reclamation guarantee (`docs/ARENAS.md:77`).
- Sticky verify is not on `dev`. On `feat/sticky-verify` (4330743) it is
  implemented for `Buffer` on all four backends behind `UNI_STICKY_VERIFY=1`
  (`4330743:SPEC.md:900`, `4330743:frontend.py:859`); sticky slab forms stop
  with E289 (`4330743:SPEC.md:902`).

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
| `allocator_reserve`, `allocator_bytebuf_with_capacity` | `base:` | Work with any provider, including a fixed region |
| `Arena`, `arena_from_slice`, `arena_reserve`, `arena_remaining`, `arena_reset` | `base:` | Fixed backing needs no heap (`docs/FIXED-REGIONS.md:5`) |
| `Buffer`, `ByteBuf`, slices, `!T`, `Slab`/`Id` when merged | `base:` | Storage shapes; their fresh storage comes from the authority passed in |
| Pool | `base:pool` | After it takes an allocator; today it calls `buffer_reserve` (`core/pool.uni:24`), so today it is hosted |
| `system_allocator()`, `SystemAllocator` | `core:mem` | `malloc` on native, `memory.grow` on Wasm |
| `arena(bytes)` | `core:mem` | Its backing is a system allocation (`c_arena_runtime.h:93`) |
| `buffer`, `buffer_fill`, `buffer_reserve`, `clone` | `core:mem` | Shorthand for the system provider (`SPEC.md:520`) |
| `native_allocator`, `NativeAllocator` | `vendor:` wrappers only, when one ships | Needs `unsafe` and a C descriptor (`frontend.py:1657`) |

Module rules that bear on this design (owner decisions, 2026-12-10; none is
implemented):

- A file is a module and stays the unit of checking and caching. Folders are
  namespaces in the import path: `import "core:collections/map"` binds `map`.
- Imports are qualified only (`mem.system_allocator()`, `map.new_in(...)`).
  Today imports are selective, `import module.path.{name}` (`SPEC.md:53`);
  they migrate with a warning and are then removed.
- The visibility keyword becomes `pub`; today it is `export`
  (`modules.py:224`). `export(core)` (`SPEC.md:530`) generalizes to a
  package-scoped form such as `pub(package)`, so a multi-file library shares
  helpers without publishing them.
- `vendor:` is defined with its pinning format, but no binding ships until a
  real program needs one. Nothing in this design depends on a vendor module.

Rules for new code (existing `core/*.uni` files do not move):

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
| `core/pool.uni` | `base:pool` once rule 1 holds |
| `core/owned_list.uni`, `core/map.uni`, `core/key_map.uni`, `core/set.uni`, `core/key_set.uni` | `core:collections/<name>`, for example `core:collections/map`; their `_in` functions already satisfy rule 2 |
| `core/text.uni`, `core/arena_text.uni`, `core/utf8.uni` | `core:text` |
| `core/bytes.uni`, `core/bytebuf.uni`, `core/arena_bytebuf.uni` | `core:bytes` |
| `core/io.uni` | `core:io` |

## D3: explicit allocator arguments

- The only way to choose where fresh storage comes from is an argument of
  type `mut Allocator`, `mut Arena` or `mut SystemAllocator`. This is what
  the checker enforces today (`frontend.py:1673`).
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

Cost when unused: a program that never names an authority keeps its current
code. The claim is checked by artifact comparison, as
`docs/ARENAS.md:84` already requires.

## D4, D5: resource profiles

A profile answers three questions at build time and records the answers as
artifact evidence.

| Profile | System provider | Memory bound | Host calls | Targets |
| --- | --- | --- | --- | --- |
| `hosted` (default) | process heap or growable instance memory | none, 64 MiB per request | all granted capabilities | all |
| `bounded` | the same allocator, with a fixed total | `--memory-limit BYTES`, required | all granted capabilities | all |
| `freestanding` | none; reachable `core:mem` use is rejected | the fixed regions declared in source, plus fixed linear memory | none | Wasm today |

How a profile selects the allocator. Source code never switches on the
profile. It asks for an authority (`system_allocator()`, an `Arena`, or a
parameter) and the profile decides whether that request is allowed and what
stands behind it:

1. **Validation.** The compiler computes the providers reachable from the
   entry points. `freestanding` rejects any system or hosted-arena source,
   which is what `resource_profile.py:44` does today.
2. **Binding.** The system provider is bound once per program or instance.
   Under `bounded` it is the same allocator with a hard total.
3. **Evidence.** The build writes the profile, the bound and the artifact
   hash, extending `module.profile.json` and `module.memory.json`
   (`resource_profile.py:19`).

How the bound is enforced:

| Backend | Mechanism | State |
| --- | --- | --- |
| Clang Wasm, Direct Wasm | initial pages = maximum pages | exists (`backend.py:1786`, `direct_wasm.py:288`) |
| Native C | live-byte counter in `uni_allocate` and its release; a request that would pass the limit returns null, which is already "allocation failed" | to build; compiled only under `bounded` |
| Interpreter | the same counter on its allocation model | to build |

`--memory-limit BYTES` is the one spelling. On Wasm it rounds up to pages and
means what `--wasm-memory-pages` means today; the page option stays as an
alias. On Wasm the bound covers static data, stack and heap, because it is
the whole linear memory. On native it covers heap payload bytes only; stack
and static data are outside it, and the evidence file says so. Thresholds
need not match across backends (`docs/BOUNDED-MEMORY.md:26`); each backend is
tested against its own stated budget.

What a profile never does: it does not change which domain releases a live
block, and constructing a marker in source never grants a host right
(`docs/RESOURCE-PROFILES.md:27`).

Profiles are selected on the command line or in the build configuration,
next to the named collection roots. No profile is read from the environment.

## D6, D7: failure model

Two forms, split by what the operation creates.

| Operation | Form | Why |
| --- | --- | --- |
| Create storage: `arena`, `arena_from_slice`, `buffer`, `buffer_reserve`, `buffer_fill`, `clone`, `allocator_reserve`, `arena_reserve`, `slab_reserve`, every library constructor | `!T`, handled with `try` or `catch` | There is no container yet to hold a failed state |
| Append to an existing container: `buffer_push`, later ByteBuf appends, `slab_push`, map and set insert | sticky: the call returns `T`; `try Verify.verify(b)` or `try slab.verify(s)` reports the first failure | The failure is acted on once, after the build |
| Trap (bounds, overflow, stale arena token) | no unwinding; the instance is not reused | unchanged (`docs/ARENAS.md:77`) |

Rules that hold for both forms:

- Allocation failure is an ordinary error value. It never traps and never
  aborts the process.
- A failed operation leaves the container's contents, length and domain
  position unchanged (`docs/ARENAS.md:62`).
- `try op(...)` on a sticky-capable operation keeps today's meaning
  (`4330743:SPEC.md:904`), so existing programs do not change.

Sticky verify, as built on `feat/sticky-verify` and adopted here:

- The check is a qualified call: `Verify.verify(b)` for a buffer and
  `slab.verify(s)` for a slab. Owner decision (2026-12-10): there is no
  `value.method()` call syntax. The branch implements `Verify` as a core
  trait and accepts both `c.verify()` and `Verify.verify(c)`
  (`4330743:SPEC.md:908`); the method spelling is removed before the branch
  merges. A qualified name does not collide with programs' own `verify`
  functions.
- Each container place is verified, possibly unverified, or poisoned; a read
  of a possibly unverified place is E280 (`4330743:SPEC.md:914`). Function
  summaries are inferred; exports must leave containers verified
  (`4330743:SPEC.md:938`).
- The failed state is the top bit of `capacity`, free because of the 64 MiB
  cap; the header does not grow (`4330743:SPEC.md:993`).
- A plain store into a failed buffer of non-owning elements does not trap
  when out of range; the soundness argument is recorded (`4330743:SPEC.md:970`).

Decisions that differ from the sticky design document:

- `arena_reserve` and `allocator_reserve` stay `!T`. The design listed them
  as sticky carves (`origin/docs/design-sticky-alloc:docs/STICKY-ALLOC-DESIGN.md:59`); here a carve creates storage, so it
  is a constructor. Verify-once per arena (`origin/docs/design-sticky-alloc:docs/STICKY-ALLOC-DESIGN.md:176`) is deferred until
  buffers and slabs have met their gate.
- The verify call is qualified, not a method (above).
- Sticky verify is not required for phase 2. It is measured work with its
  own stop rule (`origin/docs/design-sticky-alloc:docs/STICKY-ALLOC-DESIGN.md:355`).

Gate before the flag is removed (from `origin/docs/design-sticky-alloc:docs/STICKY-ALLOC-DESIGN.md:461` and
`4330743:benchmarks/programs/RESULTS.md:112`):

1. Slice 3 measures a program that uses the sticky forms. That cost is not
   measured yet (`4330743:benchmarks/programs/RESULTS.md:112`).
2. `python3 bench_changed.py --base origin/dev --candidate HEAD --samples 1 --max-count-increase 1`
   exits 0 on all four backends.
3. Differential fixtures for push failure at each position pass on the
   interpreter, native, Clang Wasm and Direct Wasm.
4. If the native gate is missed or Wasm shows no gain, the flag stays off
   and `try` remains the only model.

The only measured figure for sticky allocation so far is a hand-edited
prototype, native only: 1,532.7M against 1,606.8M instructions on
binary-trees at depth 17 (`origin/docs/design-sticky-alloc:docs/STICKY-ALLOC-DESIGN.md:272`). It is a prototype number, not a
compiler result.

## Phase 2 exit criteria

`ROADMAP.md:64` sets the exit: allocator and memory bounds selectable per
profile, and `IO {}` a real capability. Entry is the performance close-out
(`ROADMAP.md:44`). The standing rule applies to each item: a benchmark under
the count gate, differential tests on four backends, no cost when unused
(`ROADMAP.md:57`).

Phase 2 is done when all of these hold:

1. `--profile hosted|bounded|freestanding` is accepted on every target that
   supports the profile, and an unsupported pair is rejected with a
   diagnostic, never built as hosted.
2. `--memory-limit` bounds native, Clang Wasm, Direct Wasm and the
   interpreter. `examples/bounded-memory.uni` returns its expected results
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
8. `bench_changed.py --max-count-increase 1` shows no regression on the
   benchmark programs for the default profile.

Not required for exit: sticky verify, verify-once arenas, a native
freestanding target, a total-memory proof that includes stack depth.

## Order of work

| Step | Content | Depends on |
| --- | --- | --- |
| 1 | `bounded` profile name and `--memory-limit` on Wasm, as an alias of the page option | nothing |
| 2 | Native and interpreter live-byte limit; exhaustion fixtures | 1 |
| 3 | Evidence file fields; byte-identity test for the default profile | 1 |
| 4 | `base:pool` over `allocator: mut Allocator`; freestanding build test | collections landing |
| 5 | `IO` capability | host ABI design |
| 6 | Sticky slice 3 measurement; decide the flag | `feat/sticky-verify` merged |

## Risks and open points

- **Native bound is heap-only.** It is weaker than the Wasm bound. The
  evidence file must state the scope so the two are not read as equal.
- **Eight arena slots** (`c_arena_runtime.h:17`) is a fixed table. A library
  stack that nests arenas can exhaust it; the error is "allocation failed"
  (`docs/ARENAS.md:20`). Raising it changes the token layout
  (`docs/ARENAS.md:67`) and is out of scope here.
- **Fixed regions live on the stack** (`docs/FIXED-REGIONS.md:13`), so a
  freestanding memory bound depends on stack size, which no profile proves
  (`docs/BOUNDED-MEMORY.md:31`).
- **Sticky verify relaxes one trap** (`4330743:SPEC.md:970`). It stays behind the
  flag until its parity fixtures exist for every backend.
- **For the owner to confirm:** carves staying `!T` (differs from the sticky
  design), and `--memory-limit` as the single user-facing bound option.

## Superseded documents

| Document | Status after this one |
| --- | --- |
| `docs/ALLOCATION-DOMAINS-DESIGN.md` | Superseded. Its first slice is implemented (`docs/ARENAS.md:5`); its proof obligations remain the reference for the analysis. |
| `docs/RESOURCE-PROFILES.md` | Superseded. Its proposed stages are replaced by D4 and D5. |
| `docs/ALLOCATOR-AUTHORITY.md` | Reference for the implemented API. Design decisions are here (D1 to D3). |
| `docs/BOUNDED-MEMORY.md` | Reference for the Wasm page budget. The bound option and profile are decided here (D5). |
| `docs/ARENAS.md` | Reference for the implemented arena API and limits. Placement and failure model are decided here. |
| `docs/STICKY-ALLOC-DESIGN.md` (branch `docs/design-sticky-alloc`, not on `dev`) | Still the detailed design of the typestate. Superseded on three points: carves stay `!T`, the verify call is qualified (`Verify.verify(b)`, `slab.verify(s)`), and adoption is gated as in D7. |
