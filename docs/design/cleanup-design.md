# Cleanup design: one rule for destruction, defer and drop

Status: partly built.

- Built: `Cleanup`, `MustConsume` and one destruction order (#150), with E330 to E334 and W330:
  SPEC.md "Destruction order", "Values that must be consumed" and "Infallible destruction". Task
  scopes destroy results as SPEC.md "Structured tasks" says.
- Not built: the bulk release of an arena without visiting its owners (slice S4) has no record of
  being built or measured.

Written 2026-12-10. Current behaviour is cited as `file:line` against `origin/dev` at 3db5a65.
External claims carry a URL and are marked **verified** (fetched 2026-12-10) or **unverified** (from
memory). Nothing here was measured; section 9 states what must be measured, and how, before a slice
lands.

## 1. The rule

> **Every owner is destroyed exactly once, at a point the compiler chooses
> statically, by an action that cannot fail. Anything that can fail is not
> cleanup: it is an operation, written with `try` on its own line, and the
> compiler rejects a normal exit that skips it.**

Everything below follows from that sentence:

| Question | Decision |
| --- | --- |
| When is a local destroyed? | At its last use (unchanged), never later than its scope exit |
| In what order? | The typed order that exists today (section 3), unchanged |
| What is `defer`? | A block-scoped infallible call, LIFO, before the owners of that block (unchanged) |
| `errdefer`? | No. Owners already unwind on `try`; there is nothing left for it to do |
| Can a user type define destruction? | Yes: `impl Cleanup for T`, infallible, no `try`, no contexts, static dispatch |
| What if cleanup can fail? | It is a consuming function returning `E!void`; the type is marked `MustConsume` and a normal exit that drops it implicitly is E331 |
| Arenas? | The arena's destruction is one bulk release; children are still owners, and their per-object release is elided when proven dead with the arena |
| Moved-from values? | Never destroyed. All-path moves cost nothing; a `Cleanup` type may not be moved on only some of the paths that meet (E332) |
| Traps? | Bypass all cleanup (unchanged) |

## 2. Goals

1. **Performance.** Cleanup adds no instruction that hand-written C would not
   contain: no defer stack, no drop flags, no unwinding tables, no vtable
   (ROADMAP.md:8-29 tracks the C baseline this must not regress).
2. **Safety.** No leak on any language-level exit, no double free, no use of
   a destroyed owner; the four engines agree on output and live-allocation
   counts (docs/reference/operational-contract.md:93).
3. **Zero cost when unused.** A program with no `Cleanup` impl and no
   `MustConsume` type compiles to the same bytes as today (obligation Z1).
4. **Explicit allocators and capabilities.** Destruction receives no hidden
   allocator, context or capability. Storage returns to the domain that
   issued it (SPEC.md:812, SPEC.md:841); a `Cleanup` body can reach only what
   the value itself holds.
5. **One failure rule.** Destruction is not a place where a program can fail.
   Every failure stays at a `try` line a reader can see
   (`docs/design/memory-design.md`, `:270`).
6. **Qualified calls, no hidden intent.** No `value.close()`, no guard
   objects whose only purpose is a side effect at an invisible point. Holding
   something to the end of a block is spelled `defer`.

Non-goals: trap unwinding, async drop, finalizers, reference counting,
destructors for copyable types, per-object destructors inside a bulk-freed
arena region.

## 3. What exists today

### 3.1 Timing

- Owners are destroyed after their last statically established use, at a full
  statement boundary inside the declaring block (SPEC.md:387-388). The pass
  inserts `drop` nodes (crank_lang/semantics/liveness.py:232); a live view or a pending defer
  extends the root's lifetime (SPEC.md:388-389, crank_lang/semantics/liveness.py:132-140).
- The analysis is conservative over branches and loops; earliest release on
  every path is not promised (SPEC.md:389-391).
- Several owners dying at one statement drop in reverse declaration order
  (docs/reference/operational-contract.md:78).
- Unconsumed temporaries die at the end of their full statement; each
  `while` condition evaluation has its own boundary (SPEC.md:391-394).
- Return values are captured before cleanup (SPEC.md:385). Pending owning
  arguments stay caller-owned until all arguments are evaluated, and are
  cleaned up if a later argument propagates (SPEC.md:397-399).
- `return`, `try`, `break` and `continue` run the exit cleanups of every
  scope they leave (SPEC.md:395-396, SPEC.md:647-649).

### 3.2 Order inside a value (typed destruction plans)

`DestructionPlans._plan` (crank_lang/backends/shared/backend_cleanup.py:96-141) is the single source:

| Type | Order | Source |
| --- | --- | --- |
| record | owning fields in **reverse** declaration order | crank_lang/backends/shared/backend_cleanup.py:136-137 |
| enum | active variant's payload, then the tag is cleared | crank_lang/backends/shared/backend_cleanup.py:132-134 |
| fixed array | ascending index | crank_lang/backends/shared/backend_cleanup.py:125-126 |
| buffer | committed elements ascending, then the backing | crank_lang/backends/shared/backend_cleanup.py:112-114, SPEC.md:185 |
| error union | payload only on success | crank_lang/backends/shared/backend_cleanup.py:123-124 |
| `Arena`, `ByteBuilder`, `NativeAllocator` | one release action | crank_lang/backends/shared/backend_cleanup.py:103-108 |
| `ref`, slice, scalars, `str`, `Allocator` | nothing (`owns=False`) | crank_lang/backends/shared/backend_cleanup.py:97-102, :139-140 |

### 3.3 Scope exit and defer

- Per scope, inner to outer: deferred calls in reverse registration order,
  then the remaining owners in reverse registration order
  (crank_lang/backends/shared/backend_cleanup.py:206-217; interpreter crank_lang/interpreter/runtime.py:332-340; SPEC.md:401).
- A defer is a call (crank_lang/frontend/frontend.py:1372), returns `void` (crank_lang/frontend/frontend.py:1377) and
  cannot contain `try`; a fallible call is handled with `catch`
  (crank_lang/frontend/frontend.py:1376). All three are E150.
- Names and context bindings bind at registration; values are read at exit
  (SPEC.md:401-402, SPEC.md:685-686). The native backend re-emits the
  expression at each exit under the saved environment (crank_lang/backends/c/backend.py:1076-1089):
  there is no runtime defer list. The interpreter keeps a per-block Python
  list (crank_lang/interpreter/runtime.py:309, :318-320).
- A defer may borrow an owner but not move one (crank_lang/semantics/ownership.py:135-138), and an
  owner with a pending deferred use cannot be moved (crank_lang/semantics/ownership.py:51,
  SPEC.md:240-241). Both are E160 (crank_lang/semantics/ownership.py:28).
- Exit emission does not consume scope registrations, so several exits share
  one policy (SPEC.md:582-584).

### 3.4 Moves, traps, arenas

- Use after move is rejected; branches join conservatively to "possibly
  moved" (crank_lang/semantics/ownership.py:44-47, SPEC.md:239). Outer owners cannot move inside a
  loop (crank_lang/semantics/ownership.py:49).
- A move captures the value and then clears the source
  (crank_lang/backends/shared/backend_sequence.py:5-10, crank_lang/backends/c/backend.py:369-370, crank_lang/backends/c/backend.py:1038;
  SPEC.md:577-578). The cleared descriptor is what makes a later scope-exit
  destruction of a possibly-moved local release nothing. (Read from source,
  not executed for this document.)
- Traps and host aborts bypass owners and defers; a trap inside a defer stops
  the remaining cleanup (SPEC.md:403-405, crank_lang/interpreter/runtime.py:329-331,
  docs/reference/operational-contract.md:94).
- `Arena` destruction is one action (crank_lang/backends/shared/backend_cleanup.py:105-106,
  runtime/c/c_arena_runtime.h:161). Children carved from it remain individually
  counted owners: releasing a carve does not restore bump space, and reset
  requires no live children (SPEC.md:824-826). Reset and implicit arena
  destruction are checked against the emitted drop schedule (SPEC.md:815-817).
  `Arena` cannot be moved, returned or contained (SPEC.md:817-818).
- Authorities cannot be stored or deferred (SPEC.md:842).

### 3.5 What is missing

1. No user-defined destruction: a record wrapping a foreign handle
   (`vendor:`) has no way to release it.
2. No rule for cleanup that can fail (flush, close, commit). D3 patched one
   type with E142 "`Writer` leaves scope without `flush` or `move`"
   (`docs/design/design-order.md`); it is not a general rule.
3. Arena children pay a per-object release that a bulk free makes redundant.
4. Task scopes add a new exit kind whose order is specified only in the
   concurrency design.
5. The order rules live in three places (SPEC.md:381-405, :580-584,
   docs/reference/operational-contract.md:74-85). This document is the one statement;
   SPEC.md takes it over when slice S0 lands.

## 4. Decided rules

### R1. Timing: last use, one rule for every owner

The existing rule (3.1) stays and applies to **every** owning type, including
types with a `Cleanup` impl. There is no second "scope-end" class of values.

- Reason: two timing classes would make the destruction point depend on a
  trait impl somewhere else in the program (hidden intent), and would give up
  the early release that keeps peak memory at the C level.
- Consequence: the RAII guard idiom does not exist. `let g = lock(m)` with
  no later use of `g` would release at once. The spelling is
  `mutex.lock(mut m); defer mutex.unlock(mut m)`.
- **W330**: a binding of a type with a `Cleanup` impl that is never used after
  its initialiser. The message names `defer`.
- A live view or a pending `defer` extends the lifetime, as today. That is
  the one way to hold a value to the end of a block.

### R2. Order

Unchanged from 3.1-3.3, restated as the normative list:

1. **Within a statement**: temporaries, in reverse creation order, at the end
   of the full statement.
2. **Locals dying at the same statement**: reverse declaration order.
3. **Scope exit** (fall-through, `return`, `break`, `continue`, `try`
   propagation), per scope from inner to outer: defers LIFO, then remaining
   owners in reverse registration order.
4. **Record**: the `Cleanup` body if any (R4), then owning fields in reverse
   declaration order.
5. **Enum**: the `Cleanup` body if any, then the active payload, then the tag.
6. **Array and buffer**: ascending index; a buffer then releases its backing
   to its original domain.
7. **Error paths**: a `try` that propagates destroys pending arguments
   first, then applies rule 3 up to the handler. A builder destroys committed
   elements exactly once (docs/reference/operational-contract.md:60).
8. **Return**: the value is captured first, then rule 3.
9. **Task scopes**: R7.
10. **Traps**: nothing runs.

Record fields stay reverse (C++ order) and arrays stay ascending. Rust uses
declaration order for fields; switching would change every existing schedule
for no measured gain, and docs/reference/operational-contract.md:85 forbids it.

### R3. `defer`

Kept exactly as implemented (3.3), with these points now decided rather than
incidental:

- **Block scoped**, not function scoped. A defer in a loop body runs each
  iteration. No runtime list is ever needed, so a defer never allocates.
- **Late evaluation**: argument values are read at exit, names bind at
  registration. This is the opposite of Go and is kept because it needs no
  saved copies (zero storage) and because `defer f(mut x)` must see the
  final `x`.
- **Infallible by construction**: `void`, no `try`. A fallible call must
  be `catch`ed inside the deferred function, which makes the discarded
  error visible at the definition. A defer therefore suits best-effort
  cleanup only; cleanup whose failure matters is R5.
- **No `errdefer`.** Zig needs it because memory is not owned by values;
  here every owner already unwinds on `try`. Non-memory rollback is a
  `Cleanup` type (R4) or a `MustConsume` transaction (R5) whose abandon path
  is the rollback.
- A defer cannot move an owner (a host token is the exception, R5; since 2026-12-25 it can take any
  complete owner, SPEC.md "Evaluation and cleanup"), capture a `Task` or `task.Scope`
  (`docs/design/concurrency-design.md`, E303) or name an
  authority (SPEC.md:842).
- A defer registered after a `try` that failed never runs: registration
  is positional, as in every compared language.

### R4. `Cleanup`: user-defined infallible destruction

`base:` declares one trait (trait syntax from `feat/traits-2:SPEC.md:858-866`):

```
trait Cleanup { fn cleanup(self: mut Self) }
```

`impl Cleanup for T` makes `T` an owning type whose plan starts with a direct
call to that body. Restrictions, all E330 unless noted:

1. Signature is exactly `fn cleanup(self: mut Self)`: returns `void`, no other
   parameter, no `using` context, no allocator or capability argument.
2. The body contains no `try`. A fallible call inside must be `catch`ed,
   exactly as in a defer.
3. The body cannot move `self` or any owning field out; fields are
   destroyed by the compiler after the body returns (R2.4). It may mutate
   fields.
4. The impl lives in the module that declares `T` (stricter than the
   general orphan rule, E227): a type's destruction is part of its definition.
5. `T` is a named record or enum. Not a built-in, not a copyable type, not
   a C-layout record that crosses `extern "C"` by value. A type with a
   `Cleanup` impl is never copyable.
6. Generic `impl Cleanup for Box(T)` is allowed and specialises like any impl;
   there is no `dyn Cleanup`.
7. `Cleanup.cleanup(x)` cannot be called from source (E333). A value is ended
   by its last use or by `move` into a consuming function.

Because capabilities and authorities cannot be stored in a value (SPEC.md:842,
D3 E144), a `Cleanup` body cannot do I/O or allocate through them. What remains
is exactly the intended use: releasing something the value holds directly, in
practice a foreign handle in a `vendor:` wrapper, or plain bookkeeping on its
own fields. This is a consequence of explicit capabilities, not an extra rule,
and it keeps destruction free of hidden effects.

A trap inside a `Cleanup` body behaves like any trap: remaining cleanup is
abandoned (SPEC.md:403-404). Allocation in a `Cleanup` body is impossible by
construction (no allocator argument), so destruction cannot fail for lack of
memory.

### R5. Cleanup that can fail: `MustConsume`

Under the one failure rule a failure must surface at a `try` line. A
destructor has no line. So:

- Fallible cleanup is an **ordinary consuming function**:
  `fn close(file: File) -> fs.Error!void`, called as `try fs.close(move f)`.
- `base:` declares the marker `trait MustConsume {}`. For a type that
  implements it, an **implicit** destruction on a normal exit
  (fall-through, last-use drop, `return`, `break`, `continue`, an ignored
  result, overwrite by assignment) is **E331**. The value must be moved: into
  its consuming function, to the caller, or into a container.
- On a **`try` propagation path** the value is destroyed by its ordinary
  plan, including its `Cleanup` body, which acts as *abandon* (release the
  handle, discard buffered work). No second error is produced: the error
  already propagating is the one reported. This is the same stated loss as
  "the scope reports one error and drops the rest"
  (`docs/design/concurrency-design.md`), not a
  deferred failure, because nothing is stored for later.
- A **host token** (`File`, `DirectoryAccess`) has no plan and no `Cleanup` body, so an
  error path would leak its handle. There E331 applies to `try` and
  `return fail` too, and `defer fs.discard(move file)` discharges it: a defer
  may consume a token, since the exit frees nothing of it afterwards.
- A program that must attempt the fallible step even on an error path writes
  it: `catch` at the failing line, run the consuming call, re-raise.
- Only the declaring module can destructure a `MustConsume` value (fields
  are private by default), so only it can write the consuming function.
- A container of `MustConsume` elements is itself `MustConsume`; the
  element type cannot be stored in a container that destroys elements
  implicitly unless the container is drained first. Slice S1 starts with
  locals, parameters and record fields only; buffer elements are E331 until
  a drain API exists.
- The check is purely static and emits no code (Z6).

D3's E142 is the first instance of this rule; `Writer` implements
`MustConsume` and keeps its diagnostic number (open question Q2).

### R6. Arenas: bulk release

1. Destroying or resetting an arena is **one action** regardless of how many
   blocks it issued (3.4). No per-object destructor is run *by the arena*:
   the arena does not know its children's types.
2. Children remain owners with ordinary plans, and "reset requires no live
   children" stays (SPEC.md:826). Safety keeps coming from static provenance
   (SPEC.md:827), not from the count.
3. **Bulk elision** (new): when the emitted schedule shows a child's
   destruction immediately dominated by the destruction or reset of its arena
   with no observable action between them (no call, no defer, no `Cleanup`
   body), and the child's plan consists only of releases into that arena, the
   child's plan is not emitted. The arena release accounts for the child in
   its live count in one step. A plan containing a `Cleanup` body, or a release
   into another domain (SPEC.md:812-813), is never elided: it runs at its
   ordinary point, before the arena goes.
4. A `MustConsume` value may live in arena storage; R5 still applies to it,
   and the arena cannot be reset while it is live (rule 2).
5. Fixed-region arenas still scrub the used prefix on reset and destruction
   (SPEC.md:828-830, runtime/c/c_arena_runtime.h:151-165); the scrub is the bulk
   action's cost and is not elided.

### R7. Task scopes

The concurrency design fixes the order
(`docs/design/concurrency-design.md`,
`:403-405`); this document adopts it as R2.9:

1. At the closing brace of a `task_scope` block every unjoined task is
   joined in spawn order; values of unjoined successful tasks are destroyed
   lowest spawn index first; moved arguments of never-started tasks likewise.
2. Only after the block has ended do the enclosing block's defers and owners
   run (R2.3). A scope is therefore never torn down under a running task.
3. Inside a task, R1-R6 apply unchanged. A `Cleanup` body runs on the task
   that owns the value at that point; a value moved into a task is destroyed
   by that task, or by the scope under rule 1 if the task never started.
4. Cleanup is not cancellable: a defer or `Cleanup` body does not observe the
   cancellation flag, since it contains no `try`.
5. A `MustConsume` value moved into a task follows R5 inside the task. A
   `Task(T)` handle whose `T` is `MustConsume` must be joined explicitly
   (E331 at the closing brace otherwise), because the implicit join would
   destroy the result implicitly on a normal exit.
6. Places lent `mut` to a failed scope keep the E308 rule
   (`docs/design/concurrency-design.md`); their
   destruction still runs.

### R8. Moved-from values

1. A moved-from binding is never destroyed and never readable (unchanged).
2. Moved on **every** path to a point: no destruction is emitted, and the
   source clear (`CLEAR_SOURCE`) is dead and must not survive optimisation
   (Z4).
3. Moved on **some** paths: for built-in owners the cleared descriptor is the
   flag (3.4); no separate flag byte is introduced.
4. A value whose type has a `Cleanup` impl, directly or in a field, **cannot be
   conditionally moved**: at every join it must be moved on all incoming
   paths or on none (**E332**). This removes the only case that would need a
   runtime drop flag. The fix is local: move in both branches, or drop the
   `else` asymmetry by restructuring.
5. Partial moves out of a record with a `Cleanup` impl are rejected (E332);
   records without one keep today's behaviour.
6. An owner from outside a loop may be moved in it only on a path that leaves
   the loop; one with a `Cleanup` impl only before a `return`.

### R9. Traps

Unchanged: no cleanup, no `Cleanup`, no defer; use a fresh instance
(SPEC.md:403-405). A design that ran `Cleanup` on traps would need unwinding
tables or checked returns on every call, which fails goal 1.

## 5. Comparison

| | Locals | Fields | Defer | User destructor | Failure in cleanup | Source |
| --- | --- | --- | --- | --- | --- | --- |
| **Crank (this design)** | last use; reverse declaration when tied | reverse declaration | block, LIFO, late-evaluated | `Cleanup`, static, no `try` | consuming `E!void` function, `MustConsume` | this document |
| C | none | none | none in ISO C | none | n/a | GCC `cleanup` attribute: https://gcc.gnu.org/onlinedocs/gcc/Common-Variable-Attributes.html (**unverified**); WG14 `defer` TS work (**unverified**, no URL checked) |
| C++ | scope end, reverse construction | reverse declaration, after the destructor body | none | destructor, implicitly non-throwing | throwing from a destructor during unwinding terminates (**unverified**) | https://en.cppreference.com/w/cpp/language/destructor (**verified**: body, then members "in reverse order of declaration"; implicit destructors non-throwing) |
| Rust | scope end, "reverse order of declaration"; inside out across scopes | "dropped in declaration order" | none in the language | `Drop::drop(&mut self)`; `Copy` and `Drop` exclusive | returns `()`; "should generally avoid" panicking, a double panic "will likely abort" | https://doc.rust-lang.org/reference/destructors.html and https://doc.rust-lang.org/std/ops/trait.Drop.html (**verified**). Conditional moves use runtime drop flags (**unverified**) |
| Go | garbage collected | n/a | function scoped, LIFO, arguments evaluated at the `defer` statement | none (finalizers are not deterministic) | a deferred closure may assign a named result | https://go.dev/ref/spec#Defer_statements (**unverified**: the fetch was truncated before the section) |
| Zig | none | none | block, LIFO; `errdefer` on error exits | none; `deinit` by convention | `try` is not allowed in `defer` | https://ziglang.org/documentation/master/#defer (**unverified**: the fetch was truncated before the section) |
| Odin | none; "There is no automatic memory management" | none | "until the end of the scope it is in", "reverse order" | none | deferred statement is plain control flow | https://odin-lang.org/docs/overview/ (**verified**) |
| Mojo | destroyed as soon as possible after last use | n/a | none | `__del__` | n/a | https://docs.modular.com/mojo/manual/lifecycle/death (**unverified**) |
| Austral | linear values must be consumed explicitly | n/a | none | none; a consuming function | the consuming function returns the error | https://austral-lang.org/spec/spec.html (**unverified**) |

What Crank takes and why:

- From **Zig and Odin**: block-scoped LIFO `defer` with no runtime list. Go's
  function scope needs a runtime record when a defer sits in a loop.
- From **Rust and C++**: automatic, typed destruction of owners, so the error
  path needs no `errdefer`. Not taken: Rust's drop flags (R8.4 removes the
  need) and scope-end timing (R1).
- From **Mojo**: last-use destruction as the general rule, already in the
  tree (SPEC.md:387).
- From **Austral**: fallible teardown is a consuming call the compiler makes
  you write. Not taken: full linearity. `MustConsume` is opt-in per type and
  relaxed on error paths so that `try` stays usable.
- From nobody: destructors that report errors. C++ and Rust both end at
  "do not fail in a destructor", which is a convention; here it is the
  signature.

## 6. Interaction with other designs

| Design | Interaction |
| --- | --- |
| Memory (`docs/design/memory-design.md`) | D6 one failure rule (:22, :270) is why `Cleanup` has no `try` and why R5 exists. Release follows the block's original domain (:52), so a plan needs no allocator argument. Reset checked against the emitted schedule (:56) is the proof input for R6.3. Exit criterion "cleanup back to zero live allocations, per backend" (:341) is this design's fixture oracle. `--memory-limit` is unaffected: destruction never allocates |
| Concurrency (`docs/design/concurrency-design.md`) | R7 adopts its order (:161-166, :390-392) and "cleanup is not cancellable" (:403). E303 already bans capturing a task or scope in a defer. New: R7.5 (`MustConsume` results need an explicit join). `Cleanup` types need a row in its spawn type table (:235-236): movable into one task, never shared |
| Collections (`docs/reference/collections.md`) | `Cleanup` and `MustConsume` are declared in `base:` (no OS, freestanding). Consuming functions are called qualified: `try fs.close(move f)`; there is no `f.close()` (:42-49, E295). `vendor:` wrappers (:187) are the main `Cleanup` users. No existing `core/*.crk` file moves |
| Traits (`feat/traits-2:SPEC.md:858-912`) | `Cleanup` is an ordinary static trait lowered to a direct call to `Trait__Type__method`; `MustConsume` is a method-less trait. Coherence (E226) gives at most one `Cleanup` per type. R4.4 is stricter than E227. Generic code may bound `T: MustConsume`; an unbounded `T` instantiated with a `MustConsume` type is checked after specialisation |
| Handles (D2, E240-E245) | Clearing or destroying a slab is a bulk action like R6.1. Elements with a `Cleanup` impl are destroyed ascending (R2.6) before the storage goes; R6.3 elision applies when the element plan is trivial |
| Capabilities (D3) | E142 becomes an instance of R5. E144 (no capability in storage) is what keeps `Cleanup` bodies effect-free |
| C interop (D5) | A `take`/`give` contract (E216) transfers the duty to destroy; a `Cleanup` record cannot cross by value (R4.5) |

## 7. Per-backend lowering

| | Interpreter | Native C | Clang Wasm | Direct Wasm |
| --- | --- | --- | --- | --- |
| Today | `block` runs defers then resources in `finally` for language exits only (crank_lang/interpreter/runtime.py:307-340); `release` (crank_lang/interpreter/runtime.py:363); `drop` statement (crank_lang/interpreter/runtime.py:438) | `cleanup(depth)` re-emits defers and `destroy` per exit (crank_lang/backends/c/backend.py:1076-1089); plan actions (crank_lang/backends/c/backend.py:1041-1075); `drop` statement (crank_lang/backends/c/backend.py:1189) | same emitted C as native | `drop` and `defer` statements (crank_lang/backends/direct_wasm/direct_wasm.py:164) over the shared plans (SPEC.md:580-584) |
| `Cleanup` (S2) | `release` calls the impl function with the value bound `mut` before releasing fields | new plan action `CallDrop(symbol)` placed first in the record or enum plan (crank_lang/backends/shared/backend_cleanup.py:128-138); emitted as a direct call taking the address | same C; Clang may inline | `call` to the impl's function index with the value's address, then the existing field actions |
| `MustConsume` (S1) | none: frontend check | none | none | none |
| E332 (S3) | none: ownership check (crank_lang/semantics/ownership.py) | none; no flag | none | none |
| Arena bulk elision (S4) | skip `release` of proven children; arena release sets the live count | omit `destroy` for elided owners in `cleanup`; `uni_arena_destroy`/`uni_arena_reset` (runtime/c/c_arena_runtime.h:155-165) already drop the region | same | same decision from the shared schedule; `arena_destroy`/`arena_reset` (crank_lang/backends/direct_wasm/wasm_arena.py:121-122) |
| Task scopes | sequential executor: join order equals spawn order | per the concurrency design's lowering | same | same |

The elision and E331/E332 decisions are made once, on the shared schedule and
in the frontend, never per backend, so differential parity holds by
construction and is then confirmed by fixtures.

## 8. Zero-cost proof obligations

Each is a check a slice must pass and report with its command and artifact.

| Id | Obligation | Evidence |
| --- | --- | --- |
| Z1 | A program with no `Cleanup` impl and no `MustConsume` type emits byte-identical C and Wasm before and after each slice | `cmp` of emitted C and of both `.wasm` files for the benchmark programs; `python3 tools/bench/bench_changed.py --base origin/dev --candidate HEAD --samples 1 --max-count-increase 1` reports +0 |
| Z2 | A type with `owns=False` emits no destruction (crank_lang/backends/shared/backend_cleanup.py:139-140) | unit test on the plan; `grep` of emitted C |
| Z3 | A defer costs exactly its call at each exit: no registration store, no list | instruction count of a function with `defer f()` equals the same function with `f()` written at each exit (`tools/profiling/wasm_instruction_profile.py`; native `crank_lang/tooling/native_instruction_profile.py`) |
| Z4 | An all-path move emits no destruction of the source and no surviving clear | emitted Wasm for the fixture contains no store to the source after the move; native count equal to a hand-written C transfer |
| Z5 | Bulk elision: destroying an arena with N trivially-planned children costs instructions independent of N | counts at N = 1, 1 000, 100 000 differ only by the scrub of a fixed region |
| Z6 | `MustConsume` and E332 are compile-time only | Z1 on fixtures that use them, compared with the same fixtures with the marker removed |
| Z7 | A `Cleanup` body is one direct call, with no table and no flag | emitted C shows a direct call; Direct Wasm shows `call`, never `call_indirect` (which the count gate weighs at 4, ROADMAP.md:34-36) |
| Z8 | No drop flag exists anywhere | no new local, field or global is added by S2-S3; frame sizes of existing benchmarks unchanged |

## 9. Slice plan

Each slice is one pull request to `dev`. Focused tests only; differential
fixtures run on all four engines.

| Slice | Content | Depends on | Measurable exit |
| --- | --- | --- | --- |
| S0 | Move the order rules into one SPEC.md section (R2) and add structural tests: plan actions per type, schedule order per exit kind | none | tests in `tests/test_backend_cleanup.py` cover every row of 3.2 and every exit kind of R2.3; Z1, Z2 |
| S1 | `MustConsume` marker, E331, frontend only; `Writer` adopts it | traits on `dev` | E331 fixtures for each normal exit kind and one passing error-path fixture; Z1, Z6 |
| S2 | `Cleanup` trait, E330, E333, W330; `CallDrop` plan action on four engines | S0, traits | fixtures printing from `Cleanup` bodies agree on four engines for every R2 row; Z1, Z7, Z8 |
| S3 | E332: no conditional or partial move of `Cleanup` types | S2 | rejection fixtures; Z4, Z8 |
| S4 | Arena bulk elision (R6.3) | S0 | Z5; `config-arena` instruction counts do not rise on any backend and the release portion falls; live-allocation parity fixtures |
| S5 | Task-scope cleanup fixtures (R7) | concurrency slice C1 | spawn-order destruction observed on the sequential executor; R7.5 rejection fixture |

S1 and S4 are independent of each other and of S2. S4 is the only slice with
a performance claim; if its counts show no gain it is reported as a negative
result and not merged.

## 10. Diagnostics

The registry at `docs/design/design-order.md` is stale.
The coordinator assigned **E330-E339 and W330-W339** to cleanup
(2026-12-10); E310-E319 belongs to typed errors. The registry is not edited
by this branch; the owner adds the row.

| Code | Meaning |
| --- | --- |
| E330 | invalid `Cleanup` impl: wrong signature, `try` or a context in the body, moving out of `self`, impl outside the type's module, or a type that cannot have one (R4.1-R4.5) |
| E331 | a `MustConsume` value is destroyed implicitly on a normal exit, ignored, overwritten, or stored where it would be (R5, R7.5); for a host token also on an error path |
| E332 | conditional or partial move of a value whose type has a `Cleanup` impl (R8.4, R8.5) |
| E333 | `Cleanup.cleanup` called from source (R4.7) |
| E334 | `MustConsume` on a type that is neither an owner nor a host token |
| E335-E339 | unassigned |
| W330 | binding of a `Cleanup` type never used after its initialiser; destroyed at once (R1) |

Existing codes keep their meaning: E150 for defer form (crank_lang/frontend/frontend.py:1372-1377),
E160 for moves and deferred uses (crank_lang/semantics/ownership.py:28, :51, :137), E142 for
`Writer` (Q2), E303 and E307-E308 for task scopes.

## 11. Open owner questions

| # | Question | Recommendation |
| --- | --- | --- |
| Q1 | Should types with a `Cleanup` impl be destroyed at scope end (Rust, C++) instead of at last use? | **No.** Keep one timing rule (R1) and W330. Scope-end timing is spelled `defer`. Revisit only if `vendor:` wrappers show a pattern W330 cannot guide |
| Q2 | Does E142 stay as `Writer`'s own code or fold into E331? | **Fold into E331** in S1 and retire E142 in the registry, so one rule has one code; the message still names `flush` |
| Q3 | Should `MustConsume` also be enforced on `try` propagation paths (full linearity)? | **No.** It would force a `catch` around every `try` while such a value is live. The abandon path plus the already-propagating error is a stated loss |
| Q4 | Is the marker name `MustConsume` right? Alternatives: `MustClose`, `Linear` | **`MustConsume`**: it says what the checker demands and is not tied to files; `Linear` is jargon and would be inaccurate given Q3 |
| Q5 | Should an explicit `base` function end a value early (Rust's `drop(x)`)? | **No** for now. Last-use timing already ends it; add `base.discard(move x)` only when a fixture needs to end a value that a later defer or view would otherwise extend |
| Q6 | May record field order change to declaration order to match Rust? | **No.** Not observable without `Cleanup`, forbidden by docs/reference/operational-contract.md:85 today, and C++ interop wrappers expect reverse order |
| Q7 | Should `Cleanup` run when a Wasm instance traps? | **No** (R9). A host that needs reclamation uses a fresh instance, as today |
| Q8 | May a `Cleanup` body receive a context (`using C`) to reach an allocator or logger? | **No.** It would make destruction depend on the `with` bindings at an invisible point, and tasks do not inherit them (E302) |
