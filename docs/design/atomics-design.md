# Atomics and the memory model

Status: partly built.

- Built: `base:atomic` ([base/atomic.crk](../../base/atomic.crk)) on all four backends with E760 to
  E765, E767 and E768, SPEC.md "What tasks may share"; [cells that tasks
  share](shared-atomics-design.md) and [shared memory in the Wasm
  workers](../reference/wasm-workers.md).
- Not built: the lock-free check E766, the litmus model of slice S4, and a mutex, once or wait and
  notify (S6). `core:sync` has channels instead.

Written 2026-12-10 against `origin/dev` at 0833d20. Section 9 records what was built and how it
differs.

This document fills the item that two designs in flight leave open:

- [docs/design/concurrency-design.md](concurrency-design.md) (branch
  `docs/concurrency-design`) gives structured tasks (`task_scope`,
  `spawn`, join at the closing brace), classifies every `spawn` argument
  (section 2.4: copied, moved, read-only view shared, `mut` lent to exactly
  one task, `mut Arena` lent to one task) and states "atomics are not in
  phase 4 here" (section 10, D4-7). Its runtime already needs atomic
  counters, an atomic scope flag set by compare-and-exchange (section 5.2)
  and `sequentially_consistent` Wasm atomics (section 5.4).
- [docs/status/kernel-suitability.md](../status/kernel-suitability.md) (branch
  `docs/kernel-suitability`) section 3.5 decides that the kernel target has
  **no** `base:atomic` (it adopts the Linux kernel memory model through
  `vendor:linux`), that safe Crank has no plain racy access, and that the
  compiler must never introduce a second read of a value obtained from a
  marked access. For hosted programs it leaves C11-style atomics to this
  design.

Evidence labels follow docs/status/kernel-suitability.md: **unverified** marks a
statement from memory that must be checked before a slice relies on it.
Nothing in this document was measured; it states no performance number.

Standing owner decisions applied throughout:

- **One failure rule.** Every fallible operation is `try` at the line where
  it can fail; no sticky or deferred failure. Only `atomic.checked_add` and
  `atomic.checked_sub` are fallible here.
- **Qualified calls.** `atomic.load(counter, atomic.MemoryOrder.relaxed)`, never
  `counter.load(...)`.
- **Module layout.** `base:atomic` is freestanding (atomics are CPU
  instructions, not OS services). Blocking primitives that need the OS
  (futex, `memory.atomic.wait32`) are `core:sync`, a later design. No
  implicit context: an ordering is always an explicit argument.
- **One memory bound.** The shared Wasm memory's maximum comes from
  `--memory-limit` (`--wasm-memory-pages` is its alias), as in
  docs/design/concurrency-design.md section 5.2.

## 1. Decisions at a glance

| # | Question | Decision |
| --- | --- | --- |
| A1 | Atomic types or atomic operations on plain memory? | A type: `atomic.AtomicCell(T)`. Plain memory is never accessed atomically. |
| A2 | Which `T`? | `bool` and the integer types up to 64 bits. No floats, records or 128-bit in the first slices. Every admitted `AtomicCell(T)` must be lock-free on the target, or the program is rejected. |
| A3 | Which orderings? | Safe code: `relaxed` and `sequentially_consistent`. Inside `unsafe` (and so in `base:`/`core:` internals): also `acquire`, `release`, `acquire_release`. No `consume`, no Zig-style `unordered`. |
| A4 | How is the ordering given? | A mandatory, compile-time constant `atomic.MemoryOrder` argument. No default. |
| A5 | Overflow of atomic arithmetic? | Two explicit spellings: `atomic.wrapping_add`/`wrapping_sub` (never fail) and `try atomic.checked_add`/`checked_sub` (compare-exchange loop; fails without storing). |
| A6 | Native lowering | C11 `<stdatomic.h>` (`_Atomic(T)` storage, `atomic_*_explicit`), included only when `base:atomic` is reachable. |
| A7 | Wasm lowering | All orderings become the threads proposal's sequentially consistent opcodes. Without shared memory (no `core:thread`), both Wasm backends emit plain loads and stores. |
| A8 | Ownership | A read-only view of a `AtomicCell` permits atomic operations. That is the only interior mutability in safe Crank; no other spawn rule changes. |
| A9 | Data-race freedom | Safe Crank is data-race free by construction; the guarantee stops at `unsafe` raw pointers, `extern "C"`, `mmio` and the kernel target. |
| A10 | Testing | Differential fixtures on four backends, rejection fixtures per code, litmus tests checked twice: against herd7's RC11 model and by running native and Wasm binaries under threads. |

## 2. Comparison

### 2.1 Types or operations

| Language | Shape | Mixed atomic and plain access to one location |
| --- | --- | --- |
| C11 | `_Atomic` qualifier; generic `atomic_*_explicit` functions | possible through casts; a race is undefined behaviour |
| C++20 | `std::atomic<T>`; `std::atomic_ref<T>` over plain objects | `atomic_ref` allows it between phases of a program |
| Rust | `AtomicU64`, `AtomicBool`, ...; `Ordering` argument on each method | `from_ptr`/`get_mut` (exclusive) only |
| Zig | `std.atomic.Value(T)`; also `@atomicLoad` on any pointer | yes, through the builtins |
| Go (since 1.19) | `atomic.Int64`, ...; older functions on plain `int64` | yes, through the older functions |
| Linux (LKMM) | `atomic_t`, `READ_ONCE`/`WRITE_ONCE` on plain memory | yes, by design (marked accesses) |
| **Crank** | `atomic.AtomicCell(T)`, functions of `base:atomic` | no |

**Why a type (A1).** Crank's optimisers and its check elision assume that
memory under a read-only view does not change (SPEC.md "Read-only views and
origins"; commit 84ee691 rereads simple operands; `crank_lang/ir/immutable_ir.py` caches
facts). An atomic operation on plain memory would have to disable those
assumptions for every place a pointer might reach. A distinct, opaque type
confines the change to values of that type, and makes "every access to this
location is atomic" a typing fact instead of a discipline. Rejected: Zig/Go
style builtins on plain integers (mixed access, defeats the read-only view
invariant); `atomic_ref` (same, plus a lifetime question).

### 2.2 Orderings

| Ordering | C11 / C++ | Rust | Zig | Go | Wasm threads | LKMM | Crank |
| --- | --- | --- | --- | --- | --- | --- | --- |
| none, single-copy atomic only | - | - | `.unordered` | - | - | `READ_ONCE` | - |
| relaxed (coherence only) | `relaxed` | `Relaxed` | `.monotonic` | - | - | `_relaxed` | safe |
| consume | `consume` (discouraged; deprecated in C++26, **unverified**) | - | - | - | - | address dependency | - |
| acquire / release | yes | yes | yes | - | - | `_acquire`/`_release` | `unsafe` only |
| acquire_release | yes | `AcqRel` | `.acquire_release` | - | - | - | `unsafe` only |
| sequentially_consistent | yes (default) | `SeqCst` | `.sequentially_consistent` | all operations | all operations | value-returning RMW "fully ordered" | safe |

Formal reference for Crank: the C++20 model after P0668R5, in the
repaired form RC11 (Lahav et al., PLDI 2017, **unverified** citation), for
the operations of section 3 only. Wasm's model (Watt et al., "Weakening
WebAssembly", OOPSLA 2019, **unverified** citation) has only sequentially
consistent atomics, so mapping every Crank ordering to them is a
strengthening and therefore sound.

**Why `relaxed` and `sequentially_consistent` in safe code (A3).** The point of
acquire/release is to publish *non-atomic* data: write a buffer, then
release a flag; the reader acquires the flag, then reads the buffer. Safe
Crank cannot express that pattern. A task can write a place only while it
holds it `mut`, and then no other task holds any view of it (E172 via
docs/design/concurrency-design.md section 2.4); non-atomic data moves between tasks only
at `spawn` and at the closing brace, which are full synchronisation points
of the runtime. So in safe code every concurrently shared location is a
`AtomicCell`, and the only protocols are among cells. For those:

- `sequentially_consistent` everywhere gives sequential consistency for the whole program
  (SC for DRF, section 6) and is the only ordering Wasm has. It is the
  ordering to reach for.
- `relaxed` covers the dominant real use, counters and statistics read
  after join, and is what the runtime's own `live_allocations()` and
  identity-token counters need. It is still free of undefined behaviour;
  only the outcomes of section 7's load-buffering tests may differ.
- `acquire`, `release`, `acquire_release` are needed by whoever implements a
  mutex or a channel that hands out `mut` access (`core:sync`) or the
  allocator lock. Those implementations are already `unsafe` (raw pointers),
  so the orderings are available exactly there.

Rejected: Go's `sequentially_consistent` only (no cheap counter, and the runtime needs
`relaxed` natively); the full C11 set in safe code (three orderings with no
safe use, each a way to write a subtly wrong cell protocol);
`consume` (no compiler implements it other than as `acquire`). The choice
reopens if a measured benchmark shows a safe multi-cell protocol whose
`sequentially_consistent` cost matters.

## 3. Surface: `base:atomic`

```
import "base:atomic"

atomic.MemoryOrder            // enum: relaxed, acquire, release, acquire_release, sequentially_consistent
atomic.AtomicCell(T)          // T: bool, i8..i64, u8..u64, isize, usize (A2)

atomic.cell(T, value: T) -> atomic.AtomicCell(T)        // construct; not fallible
atomic.load(cell: atomic.AtomicCell(T), order) -> T
atomic.store(cell: atomic.AtomicCell(T), value: T, order)
atomic.swap(cell: atomic.AtomicCell(T), value: T, order) -> T             // previous
atomic.compare_exchange(cell: atomic.AtomicCell(T), expected: T, desired: T,
                        success: atomic.MemoryOrder, failure: atomic.MemoryOrder)
    -> atomic.Exchanged(T)          // record { swapped: bool, observed: T }
atomic.wrapping_add(cell, value, order) -> T      // previous; integers only
atomic.wrapping_sub(cell, value, order) -> T
atomic.checked_add(cell, value, order) -> number.Error!T   // fails with Overflow, stores nothing
atomic.checked_sub(cell, value, order) -> number.Error!T
atomic.bit_and(cell, value, order) -> T           // previous; integers and bool
atomic.bit_or(cell, value, order) -> T
atomic.bit_xor(cell, value, order) -> T
atomic.fence(order)
```

Rules:

- Every `cell` parameter is an ordinary read-only (borrowed) parameter.
  Calling these functions is the only way to touch a cell's value; there is
  no field projection, equality, hashing, printing or `view` of its bytes
  (E764).
- `AtomicCell(T)` is neither copyable nor clonable (E761): a copy would be a
  non-atomic read. It is an owner with no cleanup, so it may be a local, a
  record field, a fixed-array element, a `Buffer` element or an arena
  allocation, and it moves with `move` like any owner. A record or array that
  contains a cell is therefore not copyable either.
- Size and alignment of `AtomicCell(T)` both equal `size_of(T)` on every target
  (native asserts `_Alignof(_Atomic(T)) == sizeof(T)`; Wasm atomics trap on
  misalignment, so the layout must guarantee it).
- `compare_exchange` is the strong form. A `compare_exchange_weak` is added
  only if a measured LL/SC target loop needs it.
- `checked_add` is a load and compare-exchange loop: it computes the checked
  sum of the observed value and either stores it or returns the
  `overflow` error without storing. The failure is reported at its own
  `try` (one failure rule). `wrapping_add` is the hardware fetch-add and
  matches the existing `wrapping_add` hash primitive's name.
- No blocking: `wait`/`notify` are `core:sync` (section 10).
- `atomic.cell` is a constant expression when `value` is.

Example (strategy A or B, docs/design/concurrency-design.md):

```
import "base:atomic"
import "base:task"

fn count_matches(part: []u8, needle: u8, hits: atomic.AtomicCell(u64)) {
    for b in part {
        if b == needle {
            atomic.wrapping_add(hits, 1, atomic.MemoryOrder.relaxed)
        }
    }
}

fn total(executor: task.Executor, data: []u8, needle: u8) -> task.Error!u64 {
    let hits = atomic.cell(u64, 0)
    let half = data.len / 2
    try task_scope tasks = task.scope(executor, task.Policy.fail_fast) {
        try spawn tasks, count_matches(data[0..half], needle, hits)
        try spawn tasks, count_matches(data[half..data.len], needle, hits)
    }
    return atomic.load(hits, atomic.MemoryOrder.relaxed)
}
```

(Scope and spawn syntax as in docs/design/concurrency-design.md section 2.2; `hits` is
a read-only view shared by both tasks, section 4.)

## 4. Ownership, views and arenas

- **Spawn classification.** One row is added to docs/design/concurrency-design.md
  section 2.4: *a read-only view whose type contains `atomic.AtomicCell` is shared
  with any number of tasks; the root is read-only for non-atomic writes
  (E172 as today) and atomic operations through any of the views are
  allowed.* Nothing else changes: a cell passed `mut` is lent to one task
  like any `mut` place, and a moved cell is the existing move rule.
- **Arenas.** A cell may live in an arena. A `mut Arena` lent to one task
  locks its root in the parent, and E172 already rejects a lend while a
  read-only view rooted in that arena is live, so a task cannot allocate in
  or reset an arena whose cells other tasks are using. The structured scope
  joins every task before the closing brace, so no cell outlives the arena
  that holds it. Arena bump allocation stays non-atomic (an arena is lent to
  one task); only the arena slot table and the runtime counters become
  atomic, and only in artifacts that link `core:thread` (docs/design/concurrency-design.md
  section 5.2).
- **Address stability.** A cell is not moved while any view of it is live
  (existing rule), so a later `core:sync` wait on a cell's address is
  sound.
- **Raw pointers.** `Ptr(T)`/`MutPtr(T)` require plain data
  (docs/design/unsafe-model-design.md U2); a cell is not plain data, so a pointer to a
  cell, to storage containing one, or a pointer cast that produces one is
  E765. The `unsafe` orderings (A3) apply to cells, not to raw memory; a
  later `base:atomic` extension for raw memory needs its own design.
- **Kernel target.** No `base:atomic` (docs/status/kernel-suitability.md 3.5). Importing
  it in the kernel target, or importing it together with `vendor:linux`'s
  marked accesses in one module, is E767.
- **C interop.** A cell is not an `extern "C"` parameter, return or C-ABI
  record field (E768) until the interop design defines `_Atomic` layout
  sharing.

## 5. Lowering

### 5.1 Native C

- `base:atomic` reachable: each operation is a GCC/Clang `__atomic_*`
  builtin on the cell's plain storage, so no header is included and a native
  freestanding object (docs/status/kernel-suitability.md K0, which rejects every header
  with E721) can hold atomic cells. The kernel target (`--no-trap`) still
  rejects `base:atomic` with E767. Not reachable: emitted C is unchanged.
- `AtomicCell(T)` is `_Atomic(T)` storage; `atomic.cell` is
  `atomic_init` or a constant initializer.
- Each operation is one `atomic_*_explicit` call with the matching
  `memory_order_*` constant: `load`/`store`/`exchange`,
  `compare_exchange_strong_explicit`, `fetch_add`/`fetch_sub` on the
  unsigned representation (so wrapping is defined for signed `T`),
  `fetch_and`/`fetch_or`/`fetch_xor`, `atomic_thread_fence`.
- Lock-freedom (A2) is checked at build time:
  `_Static_assert(ATOMIC_LLONG_LOCK_FREE == 2, ...)` (and the matching
  macro per width) in the emitted C, mapped to E766 at the Crank line. This
  also guarantees no `libatomic` dependency.
- Expected instructions (verified 2026-12-10 with clang 22.1.8, `-O2
  -ffreestanding`, `llvm-objdump -d` on a 64-bit `_Atomic` probe; slice
  S3 keeps this as a CI disassembly test): x86-64 `relaxed` and `sequentially_consistent`
  load are both `movq`; `sequentially_consistent` store is `xchgq`; `fetch_add` is
  `lock xaddq`; strong compare-exchange is `lock cmpxchgq`. AArch64 with
  `-march=armv8.1-a` (LSE): `sequentially_consistent` load `ldar`, `relaxed` load
  `ldr`, `sequentially_consistent` store `stlr`, `fetch_add` `ldaddal`, compare-exchange
  `casal`. `_Static_assert(ATOMIC_LLONG_LOCK_FREE == 2)` holds for both.

### 5.2 Clang Wasm

- Without `core:thread`: compiled as today, without `-matomics`. LLVM's
  WebAssembly backend then lowers atomics to plain accesses for a
  single-threaded module (verified 2026-12-10, clang 22.1.8,
  `--target=wasm32 -O2` without `-matomics`: `atomic_fetch_add` becomes
  `i64.load`/`i64.add`/`i64.store`, `atomic_load`/`atomic_store` become
  `i32.load`/`i32.store`, strong compare-exchange becomes
  `i32.load`/`i32.eq`/`select`/`i32.store`, and `atomic_thread_fence`
  emits nothing; no `0xFE` byte decodes as an opcode). Imports, memory
  flags and size are unchanged.
- With `core:thread` (concurrency slice C6): `-matomics -mbulk-memory
  -pthread`, linked with `--shared-memory --import-memory` and
  `--max-memory` derived from `--memory-limit`. Every ordering becomes the
  same sequentially consistent opcode (A7).

### 5.3 Direct Wasm

- Without shared memory: a cell is an ordinary aligned slot and every
  operation is the plain sequence (`i64.load`, `i64.add`, `i64.store`,
  ...). `atomic.fence` emits nothing. Byte-identical modules for programs
  that do not import `base:atomic`.
- With shared memory (after concurrency C6): `crank_lang/backends/direct_wasm/wasm_binary.py` gains the
  `0xFE` prefix, the shared flag on the memory limits, and the opcodes
  `*.atomic.load`, `*.atomic.store`, `*.atomic.rmw.{add,sub,and,or,xor,xchg,cmpxchg}`
  in widths 8/16/32/64 and `atomic.fence`. Opcode values checked
  2026-12-10 against clang 22.1.8 `-matomics` output decoded by
  `llvm-objdump` (prefix `0xFE`, then): `atomic.fence` `0x03` (followed
  by a zero byte), `i32.atomic.load` `0x10`, `i64.atomic.load` `0x11`,
  `i32.atomic.load8_u` `0x12`, `i32.atomic.load16_u` `0x13`,
  `i32.atomic.store` `0x17`, `i64.atomic.store` `0x18`,
  `i32.atomic.store8` `0x19`, `i32.atomic.rmw.add` `0x1E`,
  `i64.atomic.rmw.add` `0x1F`, `i32.atomic.rmw8.add_u` `0x20`,
  `i32.atomic.rmw.xchg` `0x41`, `i32.atomic.rmw.cmpxchg` `0x48`,
  `i64.atomic.rmw.cmpxchg` `0x49`. S3 still checks the full table with an
  independent decoder. Narrow signed types use the `_u` forms followed
  by `i32.extend8_s`/`extend16_s` (or the `i64` forms). The memarg
  alignment equals the natural alignment, which the layout of section 3
  guarantees. `checked_add` is a `cmpxchg` loop in a Wasm `loop` block.

### 5.4 Interpreter

Single-threaded under strategy A, with the seeded permutation of
docs/design/concurrency-design.md section 5.4; cells are plain values with the checks of
section 3. It is the semantic oracle for single-task behaviour, not for weak
outcomes (those are section 7).

### 5.5 Optimiser rules

- An `atomic.*` call has a new `atomic` effect in `crank_lang/semantics/function_effects.py`.
  Calls with that effect are never merged, duplicated, hoisted, sunk out of
  loops or removed, and `crank_lang/ir/immutable_ir.py` and incremental reuse never cache
  a cell's value.
- An atomic call is never a "simple operand" for the reread rule of commit
  84ee691: its result is bound once to a local, and only that local may be
  reread (docs/status/kernel-suitability.md 3.5, rule 2).
- Check elision may not use a value read from a cell as a proven bound
  unless the proof is about the local holding it.

## 6. The data-race-freedom guarantee and where it stops

**Claim.** A program written in safe Crank has no data race: no two
concurrent accesses to one location where at least one is a non-atomic
write. Sketch: (1) a non-atomic write needs the place `mut` or owned; (2)
`mut` and ownership are exclusive across tasks (docs/design/concurrency-design.md
section 2.4, E172, E304); (3) the only writes reachable through a shared
view are `atomic.*` calls (A8, E764); (4) there are no mutable globals.
By the SC-for-DRF theorem of the C++ model, a safe program that uses only
`sequentially_consistent` atomics is sequentially consistent; with `relaxed` it remains
free of undefined behaviour and only cell values may show weak outcomes.

The guarantee does **not** cover, and each of these must be stated in
SPEC.md when its slice lands:

| Outside the guarantee | Why | What still checks it |
| --- | --- | --- |
| `unsafe` raw pointers | U6 states exclusivity for raw accesses but cannot check it | ThreadSanitizer on native fixtures; interpreter dynamic lend check (docs/design/concurrency-design.md P16) |
| `extern "C"` functions | C's own model; E305 rejects unsafe ones under strategy B | the C code's own tools |
| `base:mmio` | volatile is not atomic and orders nothing across tasks (docs/design/unsafe-model-design.md U10) | none; documented |
| Kernel target | LKMM through `vendor:linux` (docs/status/kernel-suitability.md 3.5) | KCSAN, lockdep |
| `acquire`/`release` protocols in `unsafe` | correctness of a hand-built lock is the implementer's | litmus tests of section 7 on `core:sync` |

## 7. Test strategy

1. **Differential fixtures, one task** (`tests/` as today, four backends):
   every operation and width, return of the previous value, wrapping at
   both ends for signed and unsigned, `checked_add` failure leaving the cell
   unchanged, `compare_exchange` with matching and non-matching expected
   value, narrow signed sign extension on both Wasm backends.
2. **Rejection fixtures**: one per code E760-E768.
3. **Zero cost when unused**: for every existing benchmark program, emitted
   C, Clang Wasm and Direct Wasm artifacts are byte-identical and
   `python3 tools/bench/bench_changed.py --base origin/dev --candidate HEAD --samples 1
   --max-count-increase 1` exits 0. A program that imports `base:atomic`
   but not `core:thread` has no `0xFE` opcode and no shared-memory flag.
4. **Lowering checks**: emitted C contains exactly one `atomic_*_explicit`
   per source call with the expected `memory_order_*`; a fixture with two
   source loads in a loop keeps two loads (section 5.5); native disassembly
   (`objdump -d`) of one function per operation matches section 5.1's table
   on x86-64 and, in CI, on an AArch64 runner.
5. **Litmus tests, model side.** A small set in a Crank litmus format
   under `tests/litmus/`: SB, MP, LB, IRIW, 2+2W, CoRR, CoWW, WRC, R, S,
   each with the ordering combinations safe code can write (`relaxed`,
   `sequentially_consistent`) plus the `unsafe` acquire/release forms for MP and WRC. A
   translator writes each as a C litmus file; herd7 (herdtools7) with its
   RC11 model produces the allowed outcome set, which is committed as the
   expected table. An optional CI job reruns herd7 when it is installed; the
   committed table is what normal CI uses.
6. **Litmus tests, hardware side** (after concurrency C4 and C6): each
   litmus program is built natively (pthreads) and for both Wasm backends
   (Node `worker_threads` on shared memory), run for a fixed iteration
   count with a barrier per iteration, litmus7-style. Pass condition: no
   outcome outside the herd7 table. Observed allowed outcomes are recorded,
   not required (x86-64 shows only SB's weak outcome; AArch64 can show MP
   and LB with `relaxed`). On Wasm every outcome must be one that `sequentially_consistent`
   allows, which also proves the opcodes are atomic.
7. **ThreadSanitizer** clean on every native strategy B fixture that uses
   cells (concurrency C4 exit, extended).
8. **Count-gate benchmark**: `atomic-counter`, one task doing N
   `wrapping_add` `relaxed` on a cell against the same loop on a local. On
   Direct Wasm without shared memory the instruction counts must be equal;
   natively the difference is reported per operation.

## 8. Diagnostics (proposed E760-E769)

E760-E769 have no user on any `origin` branch (checked with
`git grep -E "E76[0-9]"` over every remote branch on 2026-12-10).
E750-E751 belong to the trap handler, docs/status/kernel-suitability.md takes
E720-E739 and docs/status/language-gaps.md E700-E719. This design takes E760-E769;
the registry is not edited here.

| Code | Rule |
| --- | --- |
| E760 | `atomic.AtomicCell(T)` with `T` other than `bool`, `f32`, `f64` or an integer type of at most 64 bits |
| E761 | copy or `clone` of a cell, or of a record, array or buffer containing one |
| E762 | ordering argument is not a compile-time constant `atomic.MemoryOrder` member |
| E763 | ordering not valid for the operation: `load` with `release`/`acquire_release`, `store` with `acquire`/`acquire_release`, `compare_exchange` failure ordering `release`/`acquire_release`; or `acquire`/`release`/`acquire_release` outside `unsafe` (names the safe orderings) |
| E764 | a cell's value accessed other than through `base:atomic` (field projection, equality, hashing, printing, byte view, pattern match) |
| E765 | `Ptr`/`MutPtr` to a cell or to storage containing one, or a cast producing one |
| E766 | `atomic.AtomicCell(T)` not lock-free on the selected target (reported from the emitted `_Static_assert`, mapped to the Crank line) |
| E767 | `base:atomic` reachable in the kernel target, or imported with `vendor:linux` marked accesses in one module |
| E768 | cell used as an `extern "C"` parameter, return or C-ABI record field |
| E769 | reserved |

`wrapping_add`/`bit_*` on `bool` and other type mismatches are the
existing type errors, not new codes.

## 9. Implementation plan

Slices land in order; each has exits a command can check. Every exit
includes: the count gate
`python3 tools/bench/bench_changed.py --base origin/dev --candidate HEAD --samples 1
--max-count-increase 1` exits 0, and emitted C and both Wasm artifacts of
the existing benchmark programs are byte-identical.

| Slice | Scope | Needs | Measurable exit |
| --- | --- | --- | --- |
| S0 | This document; E760-E769 reserved in the registry | - | merged |
| S1 | `base:atomic` surface, `AtomicCell(T)` type, `MemoryOrder` enum, E760-E765, E767, E768 in the checker; interpreter; single-thread lowering on all four backends (native `stdatomic.h`, Wasm plain accesses) | nothing (no threads) | section 7 items 1-3 pass on four backends; each code has a rejection fixture; a module importing `base:atomic` without `core:thread` has no `0xFE` byte sequence decoded as an opcode and no shared flag (checked with the repository's Wasm decoder) |
| S2 | Optimiser rules of section 5.5: `atomic` effect, no caching, reread exclusion | S1 | section 7 item 4 (emitted-C call count and the two-loads fixture) on native and both Wasm backends; `atomic-counter` benchmark added to the count gate with equal Direct Wasm counts against the local-variable loop |
| S3 | Spawn row of section 4 (with concurrency C1); E766 lock-free assert; disassembly checks | S1, concurrency C1 | a cell shared by two tasks under strategy A gives the same result on four backends; `objdump -d` table of section 5.1 matches on x86-64 and AArch64 CI |
| S4 | Litmus model side: format, translator, herd7 table | S1 | translator output for all ten tests is committed; herd7 RC11 table committed and reproduced by the optional job |
| S5 | Shared-memory lowering: native under `core:thread`, Clang Wasm `-matomics`, Direct Wasm `0xFE` encoder | concurrency C4 and C6, S4 | hardware litmus runs: zero outcomes outside the S4 table over a fixed iteration count per test on native x86-64, native AArch64 (CI) and Node workers for both Wasm backends; ThreadSanitizer clean on cell fixtures; runtime counters (`live_allocations()`, identity tokens) switched to `relaxed` cells only in `core:thread` artifacts |
| S6 | `core:sync` (mutex, once, wait/notify) on `unsafe` acquire/release and futex / `memory.atomic.wait32` | S5, its own design | separate design document; litmus MP/WRC with acquire/release on the mutex implementation pass on all hardware targets |

S1 progress (2026-12-10, branch `feat/atomics-s1`): `base/atomic.crk` gives
the single-thread reference semantics of `cell`, `load`, `store`, `swap`,
`compare_exchange` and `wrapping_add` (all `T`) with
`MemoryOrder { relaxed, sequentially_consistent }`; `tests/pass/atomic-cell.crk` agrees on the
interpreter, native, Clang Wasm and Direct Wasm (exit 9). It is imported
as `import "base:atomic"`.
Differences from section 3 that the rest of S1 removes:
unit variants are written `MemoryOrder.relaxed`, and every operation, the
writers included, takes `ref AtomicCell(T)`: a cell is the one type whose `ref`
allows a change, so tasks share it (docs/design/shared-atomics-design.md). Native C lowers
each operation to a compiler `__atomic_*` builtin on the cell's storage
(originally C11 `stdatomic.h`; the builtins need no header, so native
freestanding objects pass E721); Clang Wasm keeps
the plain body under `#ifdef __wasm__` while memory is not shared. A
release native build of `tests/pass/atomic-cell.crk` disassembles
(`objdump -d`) to `xchg` for a `sequentially_consistent` store or swap, `mov` for a
`relaxed` store, `mov` for every load, `lock xadd` for `wrapping_add` and `lock cmpxchg` for
`compare_exchange`. `MemoryOrder` also names `acquire`, `release` and
`acquire_release`, which need `unsafe`; see the S2 follow-up below for how they
lower. E760
(`atomic-cell-string.crk`), E762 (`atomic-order-runtime.crk`), E763
(`atomic-order-unsafe.crk`, `atomic-order-load-release.crk`) and E768
(`atomic-cell-foreign.crk`) are checked. E765 rejects `Ptr`/`MutPtr` of a
cell or of storage holding one, in a type, `ptr.null`, `ptr.size_of` and
`ptr.from_address` (`atomic-cell-pointer.crk`, `atomic-cell-pointer-record.crk`,
`atomic-cell-pointer-null.crk`, `atomic-cell-device-address.crk`). E767
rejects a reachable `base:atomic` call in the kernel target, a native
`--profile freestanding --no-trap` build
(`tests/kernel-reject/atomic-cell-kernel-target.crk`, run by
`tests/test_kernel_k2.py`); its `vendor:linux` half waits for that
collection. Projection, equality, printing and destructuring of a cell
outside the module are E764 (`tests/reject/atomic-cell-projection.crk`,
`atomic-cell-equality.crk`); binding or assigning a cell, or a record
holding one, from a place is E761 (`atomic-cell-copy.crk`,
`atomic-cell-field-copy.crk`). The `wrapping_add` intrinsic now wraps at
every integer width (`tests/pass/wrapping-add-widths.crk`), and
`atomic.wrapping_add` reaches it as `int.wrapping_add`. The Wasm
modules for that test decode with `llvm-objdump -d` to no atomic opcode
and have no shared memory flag (Direct Wasm limits `01 01 01`, Clang Wasm
`00 01`).

S1 follow-up (2026-12-10, branch `feat/atomics-s2`): native C maps each
`MemoryOrder` member to the C11 memory order of the same name by variant name, so
reordering the enum cannot change the emitted ordering. `acquire`,
`release` and `acquire_release` keep their own order instead of being raised to
`sequentially_consistent`; an ordering C11 forbids for an operation (a `release` load, an
`acquire` store, a `release` compare-exchange failure) is already E763 and
would fall back to `sequentially_consistent`. E760 now also covers written types: a field,
local or parameter typed `AtomicCell(str)` or `AtomicCell(Point)` is rejected wherever
the concrete cell type is formed (`atomic-cell-field-string.crk`,
`atomic-cell-param-record.crk`); a generic `AtomicCell(T)` waits for its
argument. `tests/pass/atomic-orderings.crk` (in the four-backend corpus: `unsafe`
runs on every backend) cross-compiles with `clang --target=aarch64-linux-gnu
-O2 -fno-inline` and disassembles with `llvm-objdump -d` to `ldar`/`stlr`
for the acquire load and release store, `ldaxr`/`stlxr` for the `acquire_release`
`wrapping_add` and `compare_exchange`, and `ldxrb`/`stlxrb` for the
`release` swap on `armv8-a`; on `armv8.1-a` (LSE) the same calls are
`ldaddal`, `casal` and `swplb`. `tests/test_atomics.py` checks these
sequences when Clang and llvm-objdump are present. The x86-64 glibc
headers need `-D__float128='long double'` for this cross-compile, because
there is no AArch64 sysroot on the build host.

## 10. Open questions, with a recommendation each

1. **Floats in cells.** Recommended: not before a measured use;
   `AtomicCell(u64)` with `bits_of`/`from_bits` from the numerics design covers
   it explicitly.
2. **Wait/notify in `base:`.** Recommended: no. Blocking needs the OS or the
   host (futex, `memory.atomic.wait32` is not allowed on a browser main
   thread), so it is `core:sync` behind the Host thread capability.
3. **`fetch_min`/`fetch_max`, `compare_exchange_weak`.** Recommended: add
   each only with a benchmark that needs it.
4. **Cells in `const` data shared across tasks.** Recommended: not
   allowed; a cell is always rooted in a binding or allocation that the
   scope rules track.
5. **Exposing acquire/release to safe code.** Recommended: no (A3) until a
   measured safe multi-cell protocol shows that `sequentially_consistent` costs matter; the
   change would only relax E763.
