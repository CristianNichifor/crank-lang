# Shared atomic cells (design)

Status: built.

- Built: cells that several tasks share by `ref` (#188), native and on the [Wasm
  workers](../reference/wasm-workers.md), SPEC.md "What tasks may share". Ordinary Wasm builds run
  tasks on one thread and keep the plain body.

It extends the [atomics design](atomics-design.md) (the single-threaded S1 surface in
`base/atomic.crk`) and section 2.4 of the [concurrency design](concurrency-design.md), "What may
cross a spawn (E300-E307)", whose table gives the `mut` and `ref` loan rows and E172.

It extends docs/design/atomics-design.md (the single-threaded S1 surface in base/atomic.crk) and section 2.4 of
docs/design/concurrency-design.md, "What may cross a spawn (E300-E307)",
whose table gives the `mut` and `ref` loan rows and E172.

**Recommendation.** Let every operation of `base:atomic` take `ref AtomicCell(T)`.
A cell is then the one type whose `ref` allows a change, so several tasks can
hold the same cell at once and each of them may load, store, add and
compare-exchange. Nothing else about borrowing changes: a `ref` to any other
type stays read-only, and a cell stays not Copy (E761) with a private value
(E764). Build it in the four slices of section 8, the TSan check first.

## 1. Starting point before shared cells

base/atomic.crk declares `AtomicCell(T)` with five operations. `load` takes
`ref AtomicCell(T)`; `store`, `swap`, `compare_exchange` and `wrapping_add` take
`mut AtomicCell(T)`. Natively each body is a `__atomic_*` builtin
(crank_lang/backends/c/backend.py, `atomic_body`); under `__wasm__` the plain
body is kept, because the memory is not shared (`lower_atomic`).

A `mut` lend to a task is exclusive until the task is joined
(crank_lang/semantics/task_loans.py). So a cell can be written by one task
only, and while that task runs nobody else may even load it. The operations
are atomic and no program can use that: a shared counter, a stop flag and a
progress count all need two holders.

## 2. The change

| Operation | Today | Proposed |
| --- | --- | --- |
| `load(T, target, order)` | `ref AtomicCell(T)` | `ref AtomicCell(T)` |
| `store(T, target, value, order)` | `mut AtomicCell(T)` | `ref AtomicCell(T)` |
| `swap(T, target, value, order)` | `mut AtomicCell(T)` | `ref AtomicCell(T)` |
| `compare_exchange(T, target, expected, desired, success, failure)` | `mut AtomicCell(T)` | `ref AtomicCell(T)` |
| `wrapping_add(T, target, value, order)` | `mut AtomicCell(T)` | `ref AtomicCell(T)` |

The `mut` forms are deleted, with no period in which both exist (the project
breaks old forms before launch) and no migration aid.

## 3. Borrow rules

1. **A cell is the only type whose `ref` allows mutation.** The exception is
   by declaration (`base_atomic`), not by a trait, so no user type can claim it.
2. **A cell is not Copy** (E761, unchanged). A copy would be a read that is
   not atomic, and two copies would be two counters.
3. **No `ref` into its value** (E764, unchanged). The value leaves a cell only
   as the result of an operation, by value. `T` is limited to the scalar types
   of E760, so a result never holds a view of the cell.
4. **A `mut AtomicCell(T)` still exists** and still means the only holder: it is
   what moving, replacing or dropping a cell needs. A `mut` lend converts to
   `ref` as for any type.
5. **A record that holds a cell follows the ordinary rules for its other
   fields.** With `ref Pair`, `p.hits` may be stored to and `p.other` may
   only be read. A `ref` to the record is therefore not proof that the record
   does not change, and no backend may tell the optimizer that it is.
   Section 5.1 lists what the C backend emits today: nothing that has to go
   for a record that holds a cell, and one cast that has to go for the cell.

## 4. Task-loan rules

1. Lending `ref AtomicCell(T)` to a task is a shared loan, as for any `ref`. Any
   number of tasks and the code after the spawn may hold it at once.
2. While a shared loan is out, `mut` access to the cell is refused, as today.
   The spawner writes through a `ref` instead.
3. A cell lent to a task must outlive the scope of the task; the existing
   rule for a `ref` lend covers it.
4. A cell may not be moved or dropped while lent (existing rule).
5. `MemoryOrder.acquire`, `release` and `acquire_release` keep needing `unsafe` (E763).
   Safe code gets `relaxed` and `sequentially_consistent`, which have no ordering that a
   wrong pairing can break.

A cell gives no data race by construction: every access is one atomic
operation. It does not give a consistent view of two cells, or of a cell and
a plain field. That is a logic error the compiler does not look for.

## 5. Lowering per backend

| Backend | Lowering |
| --- | --- |
| C, native | the `__atomic_*` builtins of today, on a pointer to the storage; the parameter loses `const` and any `noalias`/read-only fact |
| C, Wasm with threads (`__wasm_atomics__`) | the same builtins, which Clang lowers to `iNN.atomic.*`; needs shared memory |
| C, Wasm single-thread | the plain body, as today; correct because one thread runs |
| direct Wasm | the plain body while the backend has no threads; `iNN.atomic.rmw.*` and `atomic.load/store` once it does. A parallel executor without them is refused, not lowered to a plain access |
| interpreter | the plain body; tasks run one at a time, so it is the reference result |

### 5.1 What the C backend says about a `ref` parameter today

Found with `rg -n "restrict|noalias|readonly" crank_lang/backends` on
2c4c2136; line numbers are of crank_lang/backends/c/backend.py.

| Line | What is emitted | For a cell |
| --- | --- | --- |
| 488-489 | `restrict` on a `mut` parameter of a scalar type only | not touched: a cell is a record and `ref` never gets it. It must stay that way: no `restrict` for a type that holds a cell |
| 492-493 | `const T *arg` for a `ref` parameter passed by address (`readonly`) | may stay for a record that holds a cell. `const` on the pointee of a parameter is no promise to Clang: the object is not defined `const`, so a write through a cast is defined |
| 652 | `atomic_body` casts the storage to `const T *` when the target is `readonly` | **must drop** for store, swap, compare_exchange and wrapping_add: the `__atomic_*` builtins that write refuse a pointer to const. `load` may keep it |
| 840-842, 956-964, 2422 | `const` pointers for captures, argument addresses and the fields of a task's argument record | may stay, for the reason of line 493 |

No `noalias`, `readonly`, `pure` or `const` function attribute is emitted
anywhere, so nothing else has to change today. Whatever Clang infers itself
it infers from bodies that contain the atomic writes, which is sound. The
rule for later work: a fact of that kind is never emitted for a parameter
whose type holds a cell at any depth (`TaskTypes.holds` answers that).

The layout does not change: a cell is its value, with the alignment of `T`.
`i64` and `u64` cells on a 32-bit target need 8-byte alignment for the
builtins to stay lock-free; the layout pass must give it, or E760 must refuse
them there.

## 6. Check plan (TSan)

1. Build each acceptance program natively with `-fsanitize=thread` and
   `task.parallel`, run it 20 times, and require no report and the expected
   output. One CI job, on the acceptance programs only.
2. A control: the same counter with a plain `i64` in an `unsafe` block must
   make TSan report. Without it a silent TSan run proves nothing.
3. `crank verify` runs the programs on the interpreter, native and Wasm and
   compares the output, as for every conformance program.
4. A rejection test per rule of sections 3 and 4 that refuses something.

## 7. Acceptance cases

The probes a1 to a4 of the safety-review task study
(/tmp/claude-1000/s/177339053671/scratchpad/f22-tasks; copy them to
tests/ when slice 1 lands, the scratch folder does not last). Each is written
with today's `mut` forms; the accepted form replaces `mut c` by `c`.
"Today" is the output of `python crank.py check <probe>` on 2c4c2136,
2026-12-16: all four are refused with E172, at the place named.

| Probe | Program | Today | Required after the change |
| --- | --- | --- | --- |
| a1-cell-two-mut | two tasks each `wrapping_add` 100000 times on one cell | E172 at 10:43, "Cannot use c while task a has it" | compiles; prints 200000 on every run; TSan silent |
| a2-cell-ref-and-mut | one task stores, one loads, same cell | E172 at 11:39, "Cannot use c while task a has it" | compiles; TSan silent |
| a3-cell-readers-caller-stores | two tasks load, the spawner stores inside the scope | E172 at 11:52, "Cannot change or move c while task a reads it" (the two `ref` lends are accepted) | compiles; prints true; TSan silent |
| a4-cell-in-record-two-readers-one-writer-field | one task stores to `p.hits`, another reads `ref Pair` (`hits` and `other`) | E172 at 12:39, "Cannot use p.hits while task a has it" | compiles; prints 1; TSan silent; `other` stays read-only |
Written with `mut c` in two tasks, a1 must keep being refused, with a hint
that names the `ref` form.

## 8. Slices

1. TSan job and the control of section 6, on a program that is legal today.
2. The five signatures and the cast of line 652 (section
   5.1). a1 to a4 pass natively.
3. Wasm with threads through C; refusal for direct Wasm with a parallel
   executor.
4. SPEC.md and docs/design/atomics-design.md updated; the `mut` forms gone.

## 9. Risks

| Risk | Mitigation |
| --- | --- |
| `ref` no longer means "does not change" for every type | the exception is one declared type; a test that a load is not hoisted out of a loop while another task stores |
| a later read-only or `noalias` fact on a `ref` parameter miscompiles silently | none is emitted today (section 5.1); the rule there binds the optimizer-facts work, with a rejection test in slice 2 |
| users expect a lock: two cells updated "together" | documented in section 4; no API suggests it |
| `compare_exchange` loops and ABA | `T` is scalar and there are no pointers in safe cells, so ABA cannot free memory; documented |
| false sharing of cells in one record | `align(N)` on the fields (SPEC.md "Field alignment") |
| direct Wasm silently non-atomic under threads | refused until the atomic instructions are emitted (section 5) |
| 64-bit cells on 32-bit targets | alignment rule or E760 (section 5) |

## 10. Alternatives rejected

- **Keep `mut` and add a `Shared(T)` wrapper.** Two types for one idea, and
  the wrapper needs the same exception to `ref`.
- **A general interior-mutability marker for user types.** It makes every
  `ref` suspect and needs `unsafe` to implement; a cell covers the cases known
  today.
- **A new `shared` borrow mode.** New syntax and a third column in every
  borrow rule, for one type.
