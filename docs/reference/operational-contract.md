# Operational contract: access, initialization, cleanup and failure

Status: implemented storage and nested-admission slices. Latest gate: 923/923
conformance cases, compiler units passed, 87 native ASan/UBSan/LSan cases and
496 Direct/Clang entry comparisons across 119 supported fixtures (238 differential
gate checks), zero unsupported. All 30 frozen paths matched after verification.
Sections 1–7 record the first storage slice; section 8 supersedes its earlier
owning-enum and nested-container admission exclusions. Replacement and indexed
extraction remain deferred. This does not claim support for arbitrary `T`.

Engines: typed-IR interpreter (`crank_lang/interpreter/runtime.py`), native C through Clang (`crank_lang/backends/c/backend.py`), Clang Wasm, and direct Wasm (`direct_wasm*.py`). Where this contract is silent, [SPEC.md](../../SPEC.md) applies.

## 1. Aliases, origins and reborrows

### Existing guarantees

- **Binding granularity.** Loans, origins and liveness are tracked per lexical binding identity (`liveness.Bindings`), not per field or index. Disjoint fields and indices are never proven independent. [existing]
- **Shared and exclusive access.** `let` forbids mutation through the binding. A `mut` parameter borrows exclusively. Overlapping argument roots are rejected when one is exclusive. Buffer and ByteBuilder mutation intrinsics capture the destination place first, then protect its roots while their remaining operands evaluate (`crank_lang/semantics/ownership.py` `protected`). [existing]
- **Transitive origins.** A view carries the set of backing bindings it may originate from. That set propagates through projections, local view bindings, helper calls that forward a slice, branches and recursion (`crank_lang/semantics/origins.py`). `effective_live` keeps every possible backing root alive while the view is live. A view escapes through a return only when every possible root is a read-only slice parameter. [existing]
- **Scoped read-only aliases.** `match borrow PLACE` and `for item in PLACE` over owning-record buffers evaluate the place and its indices once. They bind a non-owning alias that is never a drop candidate (`borrow_alias`) and freeze the whole original root against mutation, moves, push, pop and grow until the arm or iteration scope and its defers finish. A later change to an index does not redirect the alias. [existing]
- **Mutable slice descriptors.** Rebinding a `mut []T` parameter redirects its local descriptor. Writes require writable backing on every possible path. Redirect sets are joined at branches, loop heads and breaks. A redirected descriptor therefore can alias another parameter's backing, so blanket `restrict` or `noalias` lowering is unsound. [existing]

### Slice 1: call-scoped mutable projection (decision D)

The slice adds no new alias binding or syntax. It admits the existing call-argument form `f(mut stablePlace[index].field)` where the place reaches an initialized element of capacity storage, including an eligible owning-record element.

1. **Single evaluation.** The root place, each index and the field path are evaluated exactly once, left to right in argument order. The index is bounds-checked against `len` (not capacity) at capture time. An index in spare capacity traps before anything changes.
2. **Reservation span.** The whole transitive root is reserved exclusively from the moment that argument's place is captured, through the evaluation of every later argument and through the call itself. A later argument that propagates with `try` releases the reservation during unwinding. No element value has changed at that point, because the call has not started.
3. **Rejected while reserved.** The same root cannot be reached through another route during the span: a later or earlier argument reading the root or a sibling field, a helper call taking the root, a redirected `mut []T` descriptor, push, pop, grow, or a move of the root or its owner. Detection works at binding granularity, as for existing mutable arguments.
4. **No owner replacement.** Through the projected `mut` parameter, the callee can mutate scalar fields and the elements of an inner copyable buffer. It cannot replace or move an owning field. The rejections of partial moves and of replacing a borrowed owner apply unchanged. No borrowed owner value escapes.
5. **No alias lifetime.** The reservation ends when the call returns. There is no drop candidate, and cleanup timing is unchanged.
6. **Deferred projections (reviewer ruling).** `defer f(mut items[i].field)` keeps existing defer semantics. The binding identities of `items` and `i` are captured at registration. The place, the index and the bounds check are evaluated at cleanup, against the backing and `len` current at that moment. Registration does not reserve the root, so push, pop and grow between registration and exit stay legal. Moving the root is rejected, as for any deferred use. An index that is out of range at cleanup traps during cleanup. A backend must not compute an element address at registration: after a relocating grow, the deferred write must land in the new slab (matrix row M6). If a backend cannot meet this, the deferred form is rejected in slice 1 rather than captured early.

### Next slices

Scoped mutable aliases that outlive a call, replace and extract, `for mut` over owning elements, and views of owning elements. [next]

## 2. Initialization states and destructor obligations

### States

Each owning slot is in exactly one state: **Uninit** (no value, no obligation), **Init** (one complete value, exactly one destruction obligation), or **MovedFrom** (statically consumed, no obligation). The ownership checker models local bindings as `(type, live, borrowed)` and joins branches conservatively: a binding is live only when it is live on every path that reaches the join. A branch that leaves on every path does not reach it. Collection slots are tracked at run time by the initialized prefix `[0, len)`. Slots at or beyond `len` are Uninit regardless of their bytes. A tag of zero is not proof of initialization. [existing]

### Transitions

| Transition | Ordering requirement | Status |
| --- | --- | --- |
| reserve | Check stride against 64 MiB before multiplying. Publish `len = 0`. A positive capacity owns one allocation. | existing |
| push | Capture the destination, then evaluate the item once. When full, grow first; when that is refused, destroy the offered item once and return `allocation failed`. Otherwise transfer the item into slot `len`, disarm it, then increment `len`, with no fallible step in between. | existing |
| pop | When empty, return `buffer empty` and keep the reservation. Otherwise transfer slot `len-1` out, disarm it, then decrement `len`. Never allocate or release. | existing |
| grow | Allocate the new slab while the old slab is live. Relocate only `[0, len)` bytewise, publish the new data and capacity, then release the old slab raw, without its children's destruction plans. On failure, change nothing. | existing |
| `List.push` | Keep the item until the push succeeds. On growth failure, preserve the list and destroy the item once. | existing |
| replace, extract, swap-remove | Not in slice 1. | next |
| copyable element reserve, push, pop, grow | The same prefix rules apply with no destruction plan. Popping a copyable element copies it out. | slice 1 |
| filled constructors (`buffer`, `buffer.fill`, `clone`, a read to the end) | Publish `capacity = len`. Zero length on the system heap publishes a null pointer with capacity 0; in an arena it owns a header. | slice 1 |
| `byte_builder.into_bytes` | Zero-copy pointer handoff, with no shrink and no copy. The published capacity is `len`, as for every legacy constructor. Release is by pointer only, so the builder's larger physical block is still freed correctly. | slice 1 |

### Partial initialization and rollback

A fallible builder keeps `0 <= k <= capacity`. When a language error unwinds the builder, the in-progress element's temporaries unwind first. Each committed element is then destroyed exactly once in ascending order, and the backing is released through its original domain ([docs/reference/buffer-foundation.md](buffer-foundation.md)). Pending owning call arguments are released if a later argument propagates (`tests/pass/argument-cleanup.crk`). [existing] The same rule for partially built record and array literal fields is specified in SPEC but is not directly covered by a named test. Matrix row 8 must cover it. [verify]

### Ownership transfer

A named owner moves only with `move name`. A fresh owning expression transfers directly. A whole-buffer move carries the prefix and release obligation together. Partial moves of fields or elements and shadowing an owning binding are rejected, except for one field of a record that ends there (`return move p.items`). A `mut` local may get another owner ([SPEC.md](../../SPEC.md#ownership)). [existing]

### Copyable move (decision B)

`move x` on a complete local of a concrete copyable type is a by-value copy. The source binding stays live and unchanged. A copyable aggregate (record, fixed array, copyable enum) is copied deeply, so later mutation of either side is invisible to the other in every engine. The interpreter must not share Python `dict` or `list` objects. Owners still consume their source. The existing rejections stay: partial moves, moves while protected or deferred, moves of borrowed bindings, and moves of outer owners that a later iteration of the loop could follow. No backend may clear, zero or retag the source of a non-owner move. [slice 1]

### Storage admission (decision C)

Admitted for reserve, push, pop, grow and capacity: numeric scalars, bool, `str`, copyable fixed arrays, copyable ordinary records, copyable enums, and the existing eligible owning records. `buffer(T, n)` stays numeric-only. Fill and clone admit copyable enums. Owning enums, buffers or fixed arrays of owners as direct elements, nested owning-element containers, ByteBuilder, views, contexts, error unions and recursive forms are rejected in slice 1. [next] Raw fixed arrays remain excluded as generic `Type` arguments; array fields in admitted records remain supported.

## 3. Cleanup timing

### Existing rules, to be preserved exactly

- **ASAP drops.** After liveness analysis, `insert_last_use_drops` places a `drop` for each owning local and consumed owning parameter at the first full-statement boundary after its last established use, within its declaring block. Branches and loops are handled conservatively. A live view or a pending defer extends the lifetime of every effective backing root. When several owners die at the same statement, they drop in descending binding identity, which is reverse declaration order.
- **Structured exits.** Return, break and continue do not insert drops. Structured cleanup handles them, and return values are captured before cleanup.
- **Scope exit.** Per scope, from inner to outer: deferred calls run in reverse registration order (LIFO), then the remaining registered owners are destroyed in reverse registration order (`CleanupScheduler.unwind`, `Interpreter.block`).
- **Defers.** Names and context bindings bind at registration, and values are read at exit. A defer must return `void`, cannot use `try`, and may take a complete owner (`defer end(move x)`), which the scope then does not destroy.
- **Temporaries.** An unconsumed temporary dies at the end of its full statement. Each evaluation of a `while` condition has its own temporary boundary. Pending call arguments remain caller-owned until all arguments are evaluated.
- **Typed destruction order.** Record fields are destroyed in reverse declaration order, through `DestroyField` over the reversed field list. Fixed arrays and initialized buffer prefixes are destroyed in ascending index order (`ForEach`, `ForEachBuffer`). An enum destroys only its active variant, then clears its tag. An error union destroys its payload only on success.

Step 1 must not replace ASAP drops with uniform lexical LIFO, and must not reverse element order. An interior alias never changes these timings. It only extends the root's lifetime under the view rule.

### Observability

Destruction order is only indirectly observable from source. Tests can watch `live_allocations()` deltas between statements and inside defers, and printing from defers. Element and field ordering therefore needs structural evidence: emitted C or IR `drop` sequences and destruction-plan actions, checked by unit tests.

## 4. Errors, traps and instances

- **Language errors** (`fail`, `buffer empty`, `allocation failed`, and host I/O errors in Wasm) are ordinary values. `try` propagation runs every defer and owner cleanup between the failure and the handler. The four engines must agree on output and live-allocation counts. [existing]
- **Traps** (bounds, overflow, division, cast, shift, stack exhaustion, an uninitialized index) and **host aborts** (exceptions, invalid callback results, reentry) bypass guest cleanup. Native terminates the process. A Wasm public entry resets the stack on the next call but does not reclaim heap blocks abandoned by the trapped invocation. Only a fresh instance guarantees complete reclamation. [existing]
- **Repeated instances.** A Wasm instance has one implicit allocator domain with process or instance lifetime. Repeated calls on one instance after *language errors* must return to the same live count and must be able to reuse freed blocks. After a *trap*, the next call may proceed, but a leak-free state is not promised. Allocation success depends on fragmentation, not on total free bytes. [existing]
- **Slice 1.** No new operation may trap where an equivalent error exists: running out of memory and hitting a capacity limit remain errors. An out-of-range mutable projection traps, as indexing does, including at deferred cleanup. After a trap there is no promise about the container. [slice 1]

## 5. Slice 1 test matrix

Row kinds:
- `+`: an accepted program. Every `.crk` fixture runs under `tools/checks/conformance.py`, which requires identical stdout on the interpreter, native, Clang Wasm and direct Wasm, and clean native ASan, UBSan and LSan. Each fixture asserts its live-allocation count.
- `−`: a reject test with the expected code on its first line.
- `E`: error recovery.
- `T`: a trap.
- `S`: a structural or unit check.

The new `.crk` fixtures and `examples/storage-collections.crk` are listed in `DIRECT_REQUIRED`.

| # | Kind | Evidence | Trace |
| --- | --- | --- | --- |
| C1 | + | `tests/pass/storage-copyable-elements.crk` | Reserve, push past the capacity, grow, LIFO pop, `buffer empty`, and capacity that never shrinks. Covers u8, i64 (pop values, a scalar regression), bool, a copyable record with a `[2]u32` field, and a copyable enum with unit, scalar and record payloads. Copy independence holds after push and pop. |
| C2 | + | `tests/pass/storage-legacy-capacity.crk` | `buffer`, `buffer.fill`, `clone`, zero-length `buffer` and zero-count fill give `capacity == len`. Zero length adds no live allocation. A full legacy buffer grows at a push. A view, a range and a `mut []u8` argument work after relocation. |
| C3 | + | `tests/pass/copyable-move.crk` | `move` of a scalar, record, fixed array or enum, and of a unit enum through `match move`, leaves the source live. Deep independence holds after mutating either side. Covered as an argument, a field initializer and a return. |
| C4 | + | `tests/pass/owned-list-copyable.crk`, `examples/storage-collections.crk` | `core.owned_list` over u8, i32, copyable records and copyable enums: growth from zero and from one, LIFO pop, and `buffer empty`. The caller's value survives a copy-in. The example's exact stdout (`123`) and zero live allocations are checked in `tests/test_storage_slice.py`. |
| C5 | E | C1 | A grow to an oversized request returns `allocation failed` and preserves `len`, capacity and values. |
| O1 | + | `tests/exit/storage-destination-order.crk` | Exact trace on legacy-constructed copyable buffers. Each indexed push, pop or grow destination is evaluated exactly once, before later operands. A `try` failure in a later item or capacity operand exits after the destination has been evaluated, and the buffer is unchanged. |
| M1 | + | `tests/pass/storage-mut-projection.crk` | `bump(mut items[index()].n)` on owning-record storage: a counter shows a single evaluation, and the write is visible. `poke(mut items[i].bytes)` mutates an inner byte. On copyable-record storage, the index is captured before it later changes. |
| M2 | E | M1 | `add(mut items[index()].n, try bad())`: the index is evaluated once, propagation leaves the element and the live count unchanged. |
| M3 | − | `tests/reject/storage-mut-projection-{read,helper,push,sibling}.crk` | E112 for a projection combined with any of: a later `ref` to the root, a helper taking the root, the whole root as a second `mut`, or a sibling element's owning field. |
| M4 | − | `tests/reject/storage-mut-projection-owner.crk` | E160: a callee replaces the projected owning field. |
| M5 | − | `tests/reject/storage-deferred-projection-move.crk` | E160: a deferred projection blocks moving the root. |
| M6 | + | `tests/pass/storage-deferred-projection.crk` | `defer bump(mut items[i].n)`, then a relocating grow, a push and a change to `i`. The write lands at cleanup at the new index, in the new slab, on both the return path and the `try`-failure path. |
| M7 | T | `tests/trap/storage-projection-spare.crk` | A projection at `items.len` inside spare capacity traps (R004). |
| M8 | T | `tests/trap/storage-deferred-projection-shortened.crk` | A deferred projection registered in bounds, followed by a pop that shortens the prefix, traps at cleanup (R004). |
| R1 | − | `tests/reject/storage-{owning-enum-element,nested-owning-element,context-element}.crk` | E122 for a direct owning enum, a nested owning-element buffer, and a context. |
| R2 | − | `tests/reject/copyable-move-owner-consumed.crk`, `enum-extra-unit-move.crk`, existing `use-after-move`, `partial-move`, `defer-move` | E160: owners still consume, and a field projection is still a partial move. |
| A1 | S | `tests/test_owning_buffer_construction.py` (`test_reserve_element_admission`, `test_reserve_rejects_context_buffer_field`), `tests/test_buffer_foundation.py` (`test_fill_type_boundary`) | Admits scalars, records with arrays, copyable enums, and a record with a copyable enum field and an owner. Rejects an owning enum, a context, and a context nested in a record field, a fixed array, an enum payload or a `Buffer` field, for both reserve and fill. |
| W1 | E | `tests/test_storage_slice.py` (`test_copyable_growth_oom_recovers_on_a_two_page_instance`), `tests/test_owned_list.py` (`test_geometric_failure_exact_retry_and_both_fail_recovery`) | Real two-page Wasm instances on Clang and direct. A 4100-slot `List(i64)` cannot grow, preserves its prefix and recovers, three times on the same instance. An owning list fits 1001 slots and fails at 1002. |
| W2 | S | `tests/test_storage_slice.py` (`test_copyable_pop_returns_values_not_addresses`) | Clang and direct Wasm return popped i64 values, not addresses. |
| S1 | S | `tests/test_backend_layouts.py` (`test_descriptors_keep_64_bit_length`), `tests/test_owning_buffer_construction.py` (`test_capacity_layout_and_typed_cleanup`), `tests/test_byte_builder.py` (`test_descriptor_layout_cleanup_and_resource_profile`) | `Buffer(T)` is 24 bytes with `len` at offset 8 and `capacity` at offset 16 on native64 and wasm32. `[]T` and `str` stay at 16 bytes with no capacity. Owning buffers plan `ForEachBuffer` then `ReleaseBuffer`. |
| S2 | S | `tests/test_owning_buffer_construction.py`, `tests/test_owned_list.py` | Byte limits come from the target stride: 2796202 slots of a 24-byte element, 64 MiB divided by 32, and a 16000024-byte record. |
| S3 | S | existing `tests/test_backend_cleanup.py` | Field, array, enum and unwind order is unchanged. The slice adds no new cleanup structure test. ASAP timing is evidenced only through live-allocation assertions placed before last uses in C1 and C2. |

The post-gate audit found and fixed nested owning-enum admission: enum payload
paths now require copyable data even when the containing record owns buffers.
`tests/reject/storage-nested-owning-enum-field.crk` and unit vectors cover nested
fields, arrays and owning-record payloads; `Tagged {mode: Mode, item: Item}` stays
admitted. Interpreter adoption is now allocation-free and preserves the backing
object. Private logical capacity metadata keeps ByteBuilder finish at `capacity=len`
without copying its spare-capacity slab. The storage transition fixture and
interpreter identity test cover no-op growth, failed growth, pop and push.

## 6. Slice 1 acceptance criteria

1. One `Buffer(T)` descriptor `{data, len, capacity}` exists per target for every admitted element type. `[]T`, the public scalar export ABI, `mut []T` redirect semantics and ByteBuilder behavior are unchanged. Every constructor and adaptation path sets capacity per section 2.
2. Admission is exactly decision C. Everything else is rejected with a diagnostic.
3. Copyable `move` copies and never clears its source on any engine. Owners still consume.
4. Call-scoped mutable projection satisfies section 1 items 1–6.
5. Cleanup timing (section 3) and the error/trap boundary (section 4) are unchanged.
6. Layout-budget tests are recomputed from the target stride, and the real out-of-memory and recovery assertions stay.
7. The original 822-case baseline is kept as history. The new rows are added. The full conformance, unit and native sanitizer gate runs after implementation and tests freeze; fixes require a new freeze and verification. There are no timed benchmarks.

## 7. Target validation inventory (read-only, 2026-12-04)

- **Host:** x86_64 only. No ARM64 hardware.
- **ARM64 emulation available:** `qemu-aarch64-static`, registered through binfmt_misc. `zig cc -target aarch64-linux-musl -static` produces static AArch64 binaries that run under emulation. A malloc and stdio smoke test passed. No glibc AArch64 sysroot or `aarch64-linux-gnu-gcc` is present, and Clang alone lacks a sysroot. AArch64 sanitizer runs have not been checked and should be assumed unavailable. Emulated execution is evidence of behavior, not of performance or exact hardware memory-model behavior.
- **Wasm:** node 25 (V8) and `gjs` (SpiderMonkey, used by `tests/wasm-spidermonkey.mjs`) are available, as are `wasm-ld` and Clang's `wasm32` target. Standalone runtimes (wasmtime, wasmer, wasm3, iwasm, WasmEdge), `wasm-opt` and `wasm2wat` are absent. No WASI sysroot is present. Standalone-runtime validation is blocked without installation, which is out of scope.

### Storage-specific ARM64 smoke

Generated C for `examples/storage-collections.crk` and
`tests/pass/storage-deferred-projection.crk` was compiled with Zig 0.17.1:

```sh
ZIG_GLOBAL_CACHE_DIR=/tmp/zigc ZIG_LOCAL_CACHE_DIR=/tmp/zigl \
  zig cc -target aarch64-linux-musl -std=c11 -O1 -static module.c -lm -o arm
qemu-aarch64-static ./arm
```

QEMU 11.1.1 produced exact output `123\n` and `recovered\n26\n`, respectively,
with exit 0 and embedded allocation-count assertions passing. These were static
AArch64 ELF binaries under user-mode emulation, not real hardware tests. No ARM
sanitizers or performance measurements were run.

## 8. Nested storage admission

A storage element, the `T` of a queried `Buffer(T)`, is a finite composition of numeric scalars, bool, `str`, concrete fixed arrays, ordinary records, enums and `Buffer` of storage elements. Views, error unions, contexts, `ByteBuilder` and recursive nominal types are excluded (E122). `buffer.fill` and `clone` stay copy-only, and `buffer(T, n)` stays numeric-only.

**Height.** Every child edge counts: a record field, an enum payload, an array element (including zero-length arrays) or a `Buffer` element. Scalars, bool, empty records and unit variants have height 0. A composite's height is one plus the maximum of its children's heights. The element's intrinsic height must be at most 64. The outer queried `Buffer` is not counted. For example, `L0 { bytes: Buffer(u8) }` has height 2, `Lk { rows: Buffer(L(k-1)) }` has height `2k + 2`, `L31` is accepted and `L32` is rejected.

**Overflow.** Exceeding the limit is a deterministic E183 at the element use, reported once per related overflow group; disconnected invalid graphs may each report an error. The verdict depends only on the type graph, not on declaration order, query order or cached state. Storage classification and nominal cycle traversal use explicit stacks. Tests cover 3,000-level chains without a host recursion error.

**Two limits.** The pre-existing generic-data guard independently limits a whole instantiated layout to 64 levels, and the two are counted differently. `core.owned_list.List(T)` adds its own record and `Buffer` levels to that guard. So `buffer.reserve(L31, n)` is accepted, but `new(L31)` from `core.owned_list` is rejected with E183. Not every maximally deep element fits inside `List`. Evidence: `tests/test_nested_storage.py`.


The [owning rows example](../../examples/owning-rows.crk) retains a popped Group and
the remaining collection across a live-allocation checkpoint, then uses both.
Independent tests cover nested buffers, active owning enum variants, grow failure,
pending-argument cleanup, alias rejection and depth/cycle boundaries. Existing
copy-only fill/clone and numeric-only zero construction remain enforced. No
replacement primitive, indexed removal, allocator change or benchmark is included.

## 9. Module-private record fields

**Module isolation.** Source identifiers with the prefix `m<digits>__` are reserved
(E207), preventing callers from forging compiler-qualified private names. Imported
code resolves names only from its own declarations, imports and builtins; it cannot
capture unprefixed entry-module functions, types, enum arms or capabilities. Backend
symbols remain unchanged. The reserved-prefix rule is a compatibility restriction.

**Marker.** A record field is public unless it carries an explicit contextual marker `private name: T`, inside a `type` declaration. Existing programs keep their meaning. Enum payloads, contexts and fixed arrays gain no marker in this phase.

**Module identity.** The loader stamps each top-level function, test, type and generic template with its defining module. Specialization, instantiation and lowering copy that stamp. Access is allowed only when the module of the code containing the access matches the module that declared the field. A template defined in module A keeps A's identity wherever it is specialized. A template defined in B gains no access to A's private fields through a type argument.

**Checked at one place.** Every path that names a field must be checked by member resolution or by record-literal field matching, whether it reads, writes or borrows. Outside the declaring module:

| Path | Outside the defining module |
| --- | --- |
| `x.f` read, `x.f = v`, `x.f += v`, `x.f[i]`, `x.f.len`, `x.f[a..b]`, `view(x.f)` | reject |
| `g(mut x.f)`, call-scoped `mut x[i].f`, `match borrow x.f`, `for v in x.f`, and buffer or ByteBuilder intrinsics on `x.f` | reject |
| Deferred calls naming `x.f` | reject at registration, using the same rule |
| A record literal `T {...}` for a type with any private field (a controlled constructor) | reject, even when every field is supplied |
| Structural `==`, `assert_equal` and `print` of a type that reaches a private field | reject. Otherwise they leak or compare hidden state. |
| Whole-value copy or move, passing by value, returning, storing in aggregates and storage, `match borrow` of the whole value, and automatic cleanup | allowed |
| UFCS `x.f()`, which is a call to a function named `f` and not a field access | unaffected |

Compiler-generated code (destruction plans, layouts, relocation and equality inside the defining module) is exempt.

**Diagnostic.** E206 "field f of T is private to module M", is reported at the access or literal.

**Validation.** Nine independent privacy tests cover the access paths above,
generic definition identity, import diamonds, forged names and reverse entry-module
capture. The full gate passed 935/935 conformance cases, 329 unit tests, 89 native
sanitizer cases and 502 Direct/Clang entry comparisons over 121 supported fixtures,
with zero unsupported. All ten frozen paths matched after the gate. The source
prefix reservation required updating the prior generated-looking-name expectations;
ordinary public fields and the contextual identifier `private` remain supported.

## 10. Scoped mutable aliases (phase 2, design advice only)

Not approved for implementation until grammar and lifetimes are agreed. Recommended constraints:
- The binding is lexical and block-scoped. It is never inferred from last use, and it extends the existing read-only `match borrow` alias machinery with write capability instead of adding a reference type.
- The place and indices are evaluated once at block entry. The whole transitive root is reserved exclusively for the block, including defers registered inside it.
- The root, every sibling route and redirected `mut []T` descriptors are blocked. Push, pop, grow, replace and move of the root are rejected for the whole block.
- The alias never escapes: no return, storage, move, capture by a defer outside the block, or view outliving the block.
- Exits run inner defers before the loan ends.
- No `restrict` or `noalias` lowering.

## 11. Consuming record destructuring (let only)

**Form.** The statement is `let Type {field: binding, ...} = source`.
- `Type` is written out exactly, including its arguments, as in `Pair(i32) {...}`. Inside a generic function, a named application such as `Box(T)` specializes with the function. A bare template name or a bare type parameter is rejected.
- Every field is named exactly once, in any order. `field` alone is short for `field: field`. There is no rest, nesting, binding annotation or `mut`.
- A trailing comma is accepted, as in record literals. `_` cannot be a destructuring binding (E002), though it remains an ordinary name for a plain `let`.
- An empty record destructures as `let Empty {} = ...`.

**Diagnostics.**

| Case | Code |
| --- | --- |
| Pattern type differs from the source type, enum, array, or error union without `try` | E103 |
| Unknown or missing field | E752 |
| Duplicate field (parser) | E753 |
| `_` as a binding (parser) | E002 |
| Source is a borrowed or `mut` parameter or a `match borrow` alias | E754 |
| Duplicate binding, redeclared binding, or a binding reusing the source local's name | E104 |
| Binding shadows a module symbol | E205 |
| Later use of the moved source, a pending defer reading the source, an owner projection, or an owning local without `move` | E160 |
| Moving a whole element out of owning storage (interior extraction) | E122 |
| Destructuring outside the defining module a record that has a private field | E206 |

**Sources.** An owning record must come from `move` of a whole owned local, including a by-value parameter, or from a fresh value: a call, a `try` call, a literal, or a `catch` result. A copyable record is copied, and its source stays live and mutable.

**Semantics.** Destructuring lowers to one atomic `destructure` IR operation, never to separate binds or field moves.
1. The source is evaluated once and completely, in its own evaluation order, before any binding exists. A failing source binds nothing.
2. Every field then transfers with no fallible work, liveness checkpoint or drop in between.
3. An owning source is disarmed once.
4. Bindings receive ids and register as owners in record declaration order, whatever the pattern order.
5. Ordinary as-soon-as-possible cleanup then applies. Unused owners drop immediately, in reverse declaration order, which is the same order as destroying the whole record.

There is no layout, ABI or allocator change.

**Coverage.**
- `tests/test_record_destructure.py`: excluded forms, generic and type-parameter rejects, single evaluation, copyable source lifetime, immediate drops, exits (`try`, return, `break`/`continue`, defer), the lowered IR shape and order, and privacy inside and outside the module.
- `tests/pass/record-destructure.crk`.
- `tests/exit/record-destructure-order.crk` and `tests/exit/record-destructure-once.crk`, which cover literal, `catch` and fallible sources.
- 22 `tests/reject/destructure-*.crk` fixtures.

All of these are in the direct-Wasm required list in `tools/checks/conformance.py`.

## 12. Owned validated Text (independent checks)

The library contract is `docs/reference/text.md`, owned by pA. This section lists the independent evidence.

- **Strict oracle.** `tests/test_text.py` runs every `test_utf8.scalar_vectors()` vector through both constructors on the interpreter and optimized native, and a one-in-seven sample on Clang and direct Wasm. Python's strict decoder is the oracle. Sentinel bytes surround each slice. Both constructors must agree. Each valid text must report its length, `eq_slice` and every `byte_at`, and return out of range just past the end. `into_bytes` must give back the same length. Live allocations must be zero after each constructor.
- **Fixed budget.** A 90000-byte input on a three-page instance fits once but cannot be copied.
  - A malformed input reports `invalid UTF-8` from `from_slice`, which proves validation runs before allocation, and from `from_bytes`, which drops the consumed buffer.
  - A valid input reports `allocation failed` from `from_slice`, leaves the source intact, and is then adopted by `from_bytes` without copying.
  - Alternating calls on one instance recover to zero live allocations on both guests.
- **Privacy, E206.** Outside `core.text` the following are rejected: reading, writing, viewing or iterating the field; buffer operations on it; a literal; destructuring; printing `Text` or a record containing one; and structural `==` on `Text` or `E!Text`. A generic body cannot name the field of an unconstrained `T` (E107). Moving a whole `Text` through a generic wrapper stays legal. The reject fixtures are `tests/reject/text-*.crk`.
- **Semantics fixture.** `tests/pass/text.crk` prints 233 and covers:
  - the BOM, NUL, noncharacters and empty text;
  - index boundaries at `len` and at `usize` max;
  - `from_slice` failing without allocating;
  - `from_bytes` dropping its input once;
  - the `into_bytes` round trip;
  - storing Text in records and owning buffers and popping it out by destructuring.

  This fixture and `examples/text-validate.crk` are in the direct-Wasm required list.

## 13. Scoped mutable aliases (independent acceptance, in progress)

The design is p9's scoped-permission plan with root's decisions. `let a = mut PLACE` binds a write-through alias for the rest of its **lexical block**; the loan does not end at last use. `for mut` over owning buffers yields one element alias per iteration. The language has no bare blocks, so tests scope aliases with `if true { ... }`.

**Matrix under test** (`tests/test_scoped_alias.py`):

| Situation | Expected |
| --- | --- |
| Scalar or owning-element write-through, place and index evaluated once, reborrow into `mut` arguments | Legal |
| Copies of copyable scalars or aggregates read through an alias | Legal, and independent of the alias |
| Any ancestor (root or intermediate alias) read, written or passed `mut` while a descendant is in scope, at every depth, including after the alias's last use | E172 |
| Sibling aliases of one root | E172; the whole root is exclusive |
| Alias declared before a branch | The root is locked in both branches |
| Alias declared inside one branch or loop body | The other branch, and code after the block, may use the root |
| Root push, pop, grow, move, read or view while an element alias or `for mut` element is in scope | E172 or E160 |
| `for mut` with a helper reading a disjoint root | Legal |
| A second descriptor to the same backing inside `for mut` | Rejected |
| Owning whole-value move, copy, extraction, destructuring or storage from an alias | E160 or E122 |
| Copyable field reads from the same alias | Legal |
| Cleanup order | LIFO: a defer registered under the alias, which may use it, runs before an earlier defer that reads the root; loans are released after the scope's defers |
| A defer registered while a child is live that names a suspended parent | E172 |
| A mutable slice descriptor redirected into alias-granted backing | Keeps that root after the alias's block ends. Roots never roll back and a dead grant authorizes nothing: root access while the descriptor is still needed is E172. |
| Write permission for a redirected or sliced descriptor | Only through existing mutable-slice rules. Read-only views and their slices never gain it. |
| A read-only view live across a write through an alias, or the reverse | E172 or E171 |
| Alias of an immutable binding | E110 |
| Alias of a non-place | Rejected |
| `mut a = mut ...` | Rejected |
| Alias used outside its block | Unknown name |

**Diagnostics, pinned after p9's freeze:**

| Case | Code |
| --- | --- |
| A locked root, sibling or ancestor; a storage root under an element alias; a view overlap; a defer under a live child | E172 |
| Access to a collection under owning `for mut` | E112, the existing exclusive-iteration code |
| Moving an alias, or anything out of one | E160 |
| Copying an owning whole value or an owning field | E122 |
| Alias of a call result | E122 |
| `mut a = mut ...` | E111 |
| Alias of an immutable binding | E110 |

A redirect on only one branch, or inside a loop, keeps the root after the join. A defer registered on the branch that holds the alias cannot name the parent; one registered before the branch can.

`tests/pass/scoped-alias.crk` prints 1, 3, 15, 158, 5. It and `examples/scoped-alias.crk` are in the direct-Wasm required list. The obsolete owning `for mut` rejection in `tests/test_owning_buffer_construction.py` became move (E160) and copy (E122) of the element alias.

No `restrict`/`noalias`, no layout change.

## 14. Staged Map and unstable Text hash (independent checks)

The library contracts are `docs/reference/map.md` and `docs/reference/text.md`, owned by pA. This slice covers `new`, `len`, `contains`, `get` (copyable V), `add` (any V), `set` (copyable V) and rehash. The initial evidence is in `tests/test_map.py`; indexed transfer and removal additions are described in section 17.

- **Hash.** `hash_unstable(Text)` and `hash_bytes_unstable(slice)` equal an independent Python port of the seeded multiply-mix on every `test_utf8` vector of four bytes or fewer.
  - Valid texts hash exactly like their bytes, and the probe leaks nothing.
  - Checked on the interpreter and native, and on a sample on both Wasm guests.
- **Forced collisions.** 240 ASCII keys share a hash residue mod 1024, so they share one probe run at every size the map reaches. `add`, `get`, `set` overwrite in place (no allocation), `duplicate key`, and absent congruent keys are checked on the interpreter and through `crank run` with a raised step budget. The workload is not reduced.
- **Semantics.**
  - Insertion/replacement mutators (`add`, `set`, `update`) validate first: an invalid key gives `invalid UTF-8`, and the consumed value is dropped once with an exact live count.
  - Duplicates give `duplicate key` with an exact live count.
  - Lookups never validate.
  - Empty keys work.
  - `set` inserts or overwrites; `get` of a missing key gives `key not found`.
- **Limits.**
  - `new(V, 0)` and `new(V, 3)` give an index of eight slots.
  - `new(V, 1048577)` and `new(V, usize max)` give `map too large`.
  - `new(V, 1048576)` is accepted on native only; there is no huge Wasm instance.
- **Out of memory on three-page guests (Clang and direct).**
  - Inserting into an exhausted instance fails only with `allocation failed`, and every acknowledged key stays readable.
  - Releasing 1 KiB filler blocks does not let the index grow. Both Wasm allocators reuse freed blocks by size without splitting or coalescing, which is an existing allocator property and not a Map defect.
  - Inserting still continues, because a failed index growth is not an error while a slot stays empty, for at least 20 further keys. It ends with a genuine allocation failure, all keys are still readable, and nothing leaks.
  - Repeated calls on one instance stay consistent and leak-free.
  - Exact live counts after a failed growth are deliberately not asserted.
- **Capacity.** `buffer.pop` never shrinks capacity, for owning and copyable elements, on the interpreter and both guests.
- **Admission and privacy.**
  - `set` and `get` with owning V are rejected (E122).
  - Copyable records and nested `Map(Map(i32))` work.
  - `Map` literal, field, `==`, print and destructuring give E206.
  - `Entry`, `probe` and `compact` are not importable (E204).
- **Code audit of `core/map.crk`.** An insert makes room in the index, the entries and the keys before it writes any of them, so every push after that uses `catch assert(false)`: a broken invariant traps.

`tests/pass/map.crk` (24, 2, 0) and `examples/map-words.crk` are in the direct-Wasm required list.

## 15. Hashed configuration parser (independent checks)

pA owns the parser contract (`docs/reports/config-hashed.md`). The linear parser, its ports and the earlier benchmark archives are unchanged. Evidence is in `tests/test_config_hashed.py`.

- **Equivalence.** The hashed program matches the linear oracle on all 217 linear vectors, the three `benchmark_config_hashed.collision_cases()` documents and twelve independent documents. Native hashed and linear programs run every case at full depth (300 and 240 keys). The interpreter (exact live count 0) runs the 217 vectors and the same twelve document shapes at depth 40. Before that reduction, the interpreter passed every case at full depth, including the three harness 240-key documents (`test_config_hashed` 7/7). That run is earlier evidence; the gated suite runs depth 40. The same grammar, UTF-8 rule, diagnostic order and digest apply.
- **Collisions and precedence.**
  - 300 keys whose `section NUL key` share a hash residue mod 1024.
  - Late duplicates, of both the first and the last key, including a CRLF and tab-spaced form.
  - A bad escape before or on the duplicate line wins: the escape is reported first and decoding happens after the duplicate check.
  - A later syntax error loses to an earlier duplicate.
  - Invalid UTF-8 anywhere wins.
  - Reopened sections keep their keys, the same key in another section is distinct, and keys before any header belong to the empty section.
- **Error discrimination.** Only `duplicate key` from `Map.add` becomes a diagnostic. Every other error propagates as `allocation failed`.
- **Memory.** The index costs memory: a temporary composite, an owned Text copy and buckets.
  - Two-page guests (Clang and direct) reproduce all 217 vectors on one reused instance.
  - The 300-key documents need more memory. On a fresh two-page instance each gives either the oracle result or `allocation failed`, and the instance stays exact afterwards.
  - A tight budget can turn a linear `duplicate-key` into `allocation failed`, because the composite is allocated before the duplicate check; this is disclosed.
  - Repeated large documents on one 64-page instance stay exact. Smaller instances fragment, because the allocators neither split nor coalesce blocks.
- **Ports.** The C, Rust, Go and Zig ports, built with the exact harness commands, match the oracle on the collision and precedence documents. This test builds four toolchains and runs only with `UNIFIED_PORT_TESTS=1`, which `scripts/ci_tool_tests.py` sets in the CI job `kernel reproducible C (x64)`. The harness's seven-variant verify checks the ports on all 223 inputs. The shared corpus is the harness `verify` run.
- **Comparison limitation, not a defect.** The ports partition chains in place and use a slot struct. Unified relocates through a reserved scratch buffer and copies the composite into a Text. Work, peak storage and out-of-memory points therefore differ, and the README must say so. No equal-allocation or compiler-only claim is made.

`benchmarks/config-hashed/config-hashed-report.crk` was in the direct-Wasm required list as an example until it moved beside its benchmark. The first gate for this slice failed at the old 240 s unit timeout before conformance ran. Its log is kept, and its leftover `report.json` from the Map gate is labelled stale and is not evidence.

## 16. Insert-only Set (independent checks)

pA owns the library contract (`docs/reference/set.md`). `core.set` wraps a private `Map(bool)` and provides `new`, `insert`, `contains` and `len`. Removal, iteration and union are not in this slice. Evidence is in `tests/test_set.py`.

- **Duplicates.** `insert` of a present key returns `false`, with `live_allocations` and `size` unchanged. This holds for 40 keys, the empty key, 240 colliding keys and an instance with no memory left.
- **Invalid UTF-8.** Malformed, overlong, surrogate and out-of-range keys give `invalid UTF-8`, never `false`, with no allocation and no change. `has` of an invalid slice is `false`. Valid multibyte keys work.
- **Owned copies.** Changing or dropping the source buffer after `insert` does not change the set. Prefixes and extensions are distinct keys.
- **Collisions and growth.** 240 keys sharing a hash residue mod 1024 are inserted starting from one bucket, then queried and reinserted (`false`, no allocation). An absent congruent key is reported absent. Checked on the interpreter (live count 0), native and both Wasm guests.
- **Limits.** `create(0)` and `create(3)` work. `create(1048577)` and `create(usize max)` give `map too large`. `create(1048576)` is checked on native only.
- **Fixed budget.** On three-page guests, filling until failure reports only `allocation failed`. Every acknowledged key stays present, the size is exact, and a duplicate still answers `false` without allocating. A retry at the failure point changes nothing. Three repeated calls on one instance each insert at least 50 keys and end with live count 0.
- **Error discrimination.** In `insert`, only the exact `duplicate key` error from `Map.add` becomes `false`; every other error propagates.
- **Privacy.** Field read, assignment, print, destructuring and the literal `Set {members: ...}` give E206 (fixture `tests/reject/set-private-members.crk`). The private helper is not importable (E204).

`tests/pass/set.crk` (3, false, true, 2, 0) and `examples/set-words.crk` are in the direct-Wasm required list.


## 17. Indexed transfers and collection removal

`buffer.replace(mut items, index, item) -> Item` and
`buffer.swap_remove(mut items, index) -> Item` return a transferred value without
an error-union wrapper. The destination and all operands are evaluated once, left
to right, before checking index against length. Ordinary operand errors leave the
collection unchanged; bad indices trap. Success performs no allocation or guest
call. Replacement keeps length and capacity; swap removal fills a non-tail hole
with the last item, disarms the old tail, reduces length and retains capacity.
Returned owners, including ignored results, use existing typed cleanup rules.
List exposes corresponding `replace` and `swap_remove` wrappers.

Map adds `take` (remove and return V), `update` (replace an existing V and return
its old value) and `remove` (drop key/value and return whether present). All
support owning V. Update validates UTF-8 before lookup; invalid/missing keys drop
the offered value once without mutation. Take and remove use bytewise lookup:
invalid UTF-8 is absent, giving `key not found` or false respectively. Set adds
`remove` returning bool. These operations do not allocate; argument construction
can still allocate. Map update reuses the stored Text key and reinserts into the
capacity vacated by extraction, with invariant failure trapping rather than
propagating after partial mutation. Bucket order remains unobservable.

Evidence: `tests/test_buffer_indexed_transfer.py` covers repeated four-engine
transfers, alias/move/type rejection, argument-error precedence even for invalid
indices and full-width bounds. `tests/test_collection_removal.py` covers owned
Map/Set reuse, congruent-key chains and an interpreter allocation-path guard.
The pass fixtures and indexed example are pinned in DIRECT_REQUIRED, alongside
prefix, empty and wide-index trap fixtures. Trap fixtures check the fault outcome,
not reclamation or safe reuse after a trap.

Runtime traps bypass guest defers and owner destruction on every engine. The
interpreter restores its host bookkeeping without unwinding guest resources.
A trapping defer stops remaining cleanup. Ordinary error propagation still runs
LIFO defers and owner cleanup. `tests/test_trap_cleanup_boundary.py` compares
fresh interpreter and Wasm runs for bounds/assertion/overflow traps, nested calls,
trapping defers and pending owners; it separately pins ordinary-error cleanup.
No post-trap instance reuse is promised. Bounded collection tests also exercise
update, take and removal after allocation exhaustion, with language-error recovery.


## Fixed regions, explicit allocator authority and key policies

The next implementation slice extends the existing domain contract, without
changing the trap/error boundary. Fixed backing is loaned until actual Arena
destruction; reset retains the loan and scrubs only the used prefix. Actual
cleanup checks include failure paths and defers before owners. Interpreter host
allocation preparation is staged before backing mutation. The exact contract is
in docs/reference/fixed-regions.md; regressions are in tests/test_fixed_region.py.

Borrowed Allocator formals select among System and hosted/fixed Arena providers.
Typed returned/stored-owner provenance and provider resource effects are separate;
a System allocation has no scoped root but is not freestanding. Core `_in`
APIs share this explicit authority. See docs/reference/allocator-authority.md.

Nominal key policies preserve semantic type identity through generic Map/Set
specialization. Only copyable keys are admitted; all runtime key arguments are
evaluated once in source order. Policies resolve to concrete direct functions,
with transitive effect restrictions checked after specialization. Rehash uses the
same policy for distribution and lookup. docs/reference/key-policies.md states the required
hash/equality laws and unbounded collision cost. tests/test_key_policies.py
covers dispatch, collision growth, owning values, OOM, policy identity, module
privacy and specialized composite keys. Combined gate: 1,129/1,129 checks, 115 sanitizer fixtures, 598 differential entry comparisons across 150 supported fixtures; all 47 frozen paths matched.
