# Concurrency: structured tasks and cancellation (phase 4 design)

Status: partly built.

- Built: C1 and C2 (SPEC.md "Structured tasks" and "Cancellation tokens"), the argument rules of C3
  (SPEC.md "What tasks may share", which wins where section 2.4 differs), native threads with `crank
  build --threads N` in the smaller form of section 5.2 "As built", deadlines (SPEC.md "Clocks and
  deadlines"), cancellable file and stream calls, and the opt-in [Wasm
  workers](../reference/wasm-workers.md).
- Not built: `Buffer(Task(T))`, threads in ordinary Wasm builds, and the general suspension of C7
  and C8. Native [socket grants](../reference/net.md#independent-native-grants) can suspend.

Names, syntax and codes of the open parts are fixed only when a slice lands with its SPEC.md text.
This document covers the phase 4 row of the first roadmap: "Structured tasks with cancellation on
all four backends".

It builds on these existing contracts and does not change them:

- Errors are values: `E!T`, `try`, `catch`, `fail` ([SPEC.md, Errors,
  capabilities, and allocation](../../SPEC.md#errors-capabilities-and-allocation)).
- Traps do not unwind and abandon the instance
  ([allocation domains](allocation-domains-design.md)).
- There are no mutable globals; views and `mut` borrows are checked by
  origin and exclusivity (E120, E170, E171, E172).
- Arenas are explicit, opaque and lexically rooted ([arenas](../reference/arenas.md)).
- Host callbacks are synchronous and same-instance reentry is rejected
  ([host ABI](../../HOST-ABI.md)).
- Module layout decision of 2026-12-10: `base:` is the freestanding runtime,
  `core:` is the standard library on top of it, imports are qualified, and
  **allocators and capabilities are explicit arguments; there is no implicit
  allocator or capability context.**
- One failure rule (owner decision): every fallible operation is written with
  `try` (or `catch`) on the line where it can fail. No failure is stored and
  reported later; sticky or deferred failure is not used (evidence:
  `perf/slab-reserve-proof` d70cb4f).
- One user-facing memory bound, `--memory-limit <bytes with units>`, on all
  backends (`--wasm-memory-pages` stays as an alias). Calls are qualified
  (`task.join(h)`, never `h.join()`).

This document supersedes the earlier concurrency design on branch
`docs/design-concurrency` (65a0f03, registry id D4 in
[docs/design/design-order.md](design-order.md)). Points kept from it are cited inline as
"(from D4, ...)"; section 10 lists what was kept, changed and dropped, with
the reason for each.

The review in [docs/design/concurrency-lessons.md](concurrency-lessons.md) (Erlang/OTP
and Go) is applied here: its proposed edits P1 to P16 are all accepted and
are marked "(P1)" to "(P16)" where they changed the text. Source tags such
as [E2] and [G3] refer to section 6 of that document.

## 1. Goals and non-goals

Goals:

1. A task never outlives the block that started it (structured).
2. A task receives every Host capability and every allocator through its
   parameter list. Nothing is inherited, ambient or thread-local.
3. Cancellation is cooperative and is observed as an ordinary `E!T` error, so
   the existing cleanup model (defers, owner drops on propagation) applies
   unchanged. No task is ever killed asynchronously.
4. Data races are rejected at compile time by the existing ownership rules
   plus one new argument classification, not by a runtime.
5. The same source has the same checked results on the interpreter, native,
   Clang Wasm and Direct Wasm, including on Wasm engines without threads.
6. A program that starts no task compiles to the same artifact as today.

Non-goals for phase 4: detached or daemon tasks, actors, channels as a
language feature, preemption of pure computation, a work-stealing scheduler
in the language runtime, async drop, task-local storage, and Component Model
async interfaces (phase 5 consumes this design; it is not specified here).

Also not goals, each for a stated reason:

- **First-to-finish join and `select`** (P7): which task finishes first is
  schedule-dependent by design, so a program using it has no single result
  and the parity argument of section 5 would not hold.
- **Supervision trees and automatic restart** (P4): a checked failure is
  retried by an ordinary loop around `try task_scope` / `catch`; a trap is
  recovered by the embedder (section 4.2). Note for phase 3: any `core:`
  retry helper takes an explicit attempt bound and, if it waits, a clock
  capability.
- **Hot code loading** (P9): it needs late-bound calls and long-lived
  processes; replacing a module is the embedder's operation on instances.
- **An untrappable kill** (P6): cancellation stays a request; section 4.2
  states the hang this leaves and how it is found.

## 2. Model

### 2.1 Where the pieces live

| Name | Collection | Needs the OS | Contents |
| --- | --- | --- | --- |
| `base:task` | base | no | `Scope`, `Task(T)`, `Cancel`, `Policy`, the sequential executor, `join`, `check`, `request_cancel` |
| `core:thread` | core | yes | `Pool`, a parallel executor built from a Host thread capability |
| `core:time` (phase 2/3) | core | yes | deadlines, through a Host clock capability |

`base:task` has no host imports and allocates nothing, so it is legal in the
[freestanding profile](../reference/freestanding.md). Existing `core/*.crk` files do not
move; the new files are placed so that they map onto these collection names
when collection roots land.

### 2.2 Scopes, spawn and join

Proposed grammar additions, both expressions (`task_scope` has type `E!void`,
`spawn` has type `E!Task(T)`):

```ebnf
expression = ... | "task_scope" identifier "=" expression block
                 | "spawn" identifier "," call ;
```

```
import "base:task"
import "core:fs"

error LoadError { include fs.Error, include task.Error }

fn checksum(files: fs.Files, path: []u8, mut scratch: Arena,
            cancel: task.Cancel) -> LoadError!u64 {
    let bytes = try fs.read(files, path, mut scratch)
    mut sum: u64 = 0
    for byte in bytes {
        sum = sum * 31 + (byte as u64)
    }
    try task.check(cancel)
    return sum
}

fn checksum_pair(executor: task.Executor, files: fs.Files,
                 left: []u8, right: []u8,
                 mut left_scratch: Arena, mut right_scratch: Arena) -> LoadError!u64 {
    mut total: u64 = 0
    try task_scope tasks = task.scope(executor, task.Policy.fail_fast) {
        let cancel = task.cancel_token(tasks)
        let a = try spawn tasks, checksum(files, left, mut left_scratch, cancel)
        let b = try spawn tasks, checksum(files, right, mut right_scratch, cancel)
        total = try task.join(move a)
        total += try task.join(move b)
    }
    return total
}
```

Rules:

- `task.Scope` is opaque and lexically rooted like `Arena`: it cannot be copied,
  moved, returned, stored or captured by a `defer`. Helpers may borrow it
  (`mut tasks: task.Scope`) to spawn into the caller's scope.
- `spawn scope, f(args)` takes a direct call to a named function. Crank has no
  closures, so there is no capture list to reason about: the argument list is
  the complete set of things the task can touch.
  A call through a generic function parameter is a direct call to a named
  function once specialisation has replaced the parameter with that
  function; the rule is checked on the specialised body, so a library helper
  such as a parallel map may spawn its function argument (P5). A callee
  still unknown after specialisation is E301.
- `spawn` yields `E!Task(T)` where the function returns `T` or `E!T`, and is
  written `try spawn` (one failure rule): an executor that cannot enqueue the
  task (a full pool arena) fails at the `spawn` line with `allocation failed`
  and the task does not run. A run queue at its `max_queued` limit is not a
  failure: the task then runs on the caller at the `spawn` line, exactly as
  under strategy A (P15; section 9, question 8). The sequential executor never fails here, and the
  compiler drops the test when the executor is statically `task.sequential()`.
  The task's own result is not a spawn failure; it is delivered by
  `task.join` or at the closing brace. A handle is
  an owning value whose origin is the scope; it cannot leave the block (the
  existing origin analysis applies). It may be held in a local or in a
  `Buffer(Task(T))` declared inside the block, which is how a loop fans out.
- `task.join(move handle) -> E!T` consumes the handle. It flattens: a function
  returning `E!T` joins as `E!T`, never `E!E!T`.
- At the closing brace every task not yet joined is joined, **in spawn
  order** (P3): results are collected, and values of unjoined successful
  tasks are dropped, lowest spawn index first, whatever order the tasks
  ended in. The block ends only when every task has ended. The block has two
  exits: falling through and a propagated `try` failure. `return`, `break`
  and `continue` that would leave the block are rejected (E307), because the
  scope result would have nowhere to go (P5): such an exit already carries
  its own value or target, so the error selected in section 2.3 could not
  also leave the block. Assign to an outer `mut` binding and leave after the
  scope instead. (D4 allowed `return` out of a scope after an implicit join;
  rejected here for the same reason.)
- The `task_scope` expression is error-valued (`E!void`). The existing rule
  "ignoring an error-valued expression is rejected" applies, so it is written
  with `try` or `catch`; a scope cannot fail silently.

### 2.3 Failure policy and the scope result

The policy is an explicit argument, not a default:

| Policy | A task returns an error | Scope result |
| --- | --- | --- |
| `task.Policy.fail_fast` | cancellation is requested for every task of the scope with a **higher spawn index** (from D4, "Cancellation") | the selected error, below |
| `task.Policy.join_all` | nothing; siblings continue | the selected error, below |

Selecting the error, in order:

1. An error leaving the block body itself (a `try` in the body) wins. It first
   requests cancellation, then the scope joins all tasks, then it propagates.
2. Otherwise, among tasks that were **not joined explicitly** and ended with an
   error other than a cancellation error (`task cancelled` or
   `deadline exceeded`, section 4.1), the one with the lowest spawn index.
3. Otherwise, if any such task ended with a cancellation error, the error of
   the scope's own cancellation cause: `deadline exceeded` if the flag was
   set by `time.cancel_after`, `task cancelled` in every other case (P13).
4. Otherwise success.

An error already delivered through an explicit `task.join` belongs to the
caller (it may `catch` it) and is not reported a second time.

**The scope reports one error and drops the rest** (P5). Under both
policies, the error of every task that was not joined explicitly is dropped
except the selected one. This is a stated loss, not a deferred failure: the
scope's own failure is still a `try` at the `task_scope` line. A caller that
needs every error joins every handle with `try` or `catch`; each `task.join`
is then the line where that task's failure is seen.

Spawn order, not completion time, breaks ties, so the result is a function of
which tasks failed, not of when. Because `fail_fast` cancels only tasks after
the failing one, the lowest-index task that fails on its own is never
cancelled by a sibling, so under every schedule the same task fails and the
scope result is the same (from D4, "Cancellation"). An error leaving the block
body cancels all tasks; it wins by rule 1, so this stays deterministic.

Prior art (P3): when a child terminates, OTP's `rest_for_one` supervisor
strategy terminates only the children after it in start order [E2] (and
then restarts them, which this design does not). The same dependency
reading applies here: spawn a task after the tasks it logically depends on,
and a failure cancels only its dependants.

### 2.4 What may cross a spawn (E300-E307)

As built (C3), with these choices:

- A loan ends at the `task.join` of its task, not only at the closing brace
  (section 9, question 5). Spawns stand at the top level of their block, and
  only a join that runs for certain ends a loan, so the analysis needs no
  flow: it drops the loans of one task. Without it, "spawn, join, use the
  result, spawn again" would need a scope for each step.
- The rules hold for every executor, the sequential one too. A library then
  stays correct when its caller passes another executor.
- A conflict is an error. An earlier build let the second task wait without a
  word, which hid that nothing ran in parallel.
- Arenas are held by what is behind the arguments, not only by `mut Arena`: two
  owners from one arena cannot go to two tasks, since both may grow there. The
  releases that the compiler inserts count like any use (`TaskAllocators.held`):
  the caller may not end such an owner beside the task. An owner that ends by its
  last use lives on until the join; one that ends with a block, an assignment or a
  statement is E172. The pool hides such a race, because the caller waits for a
  batch before it goes on, so `beside` in `tests/test_task_scope.py` runs a task
  on a thread of its own until its join, which is all that the rules allow.
- A loan covers fields and constant indices (`mut sums[1]`). The views of one
  record count as one: splitting them needs origins per field, and passing the
  slice itself does the same.
- The arena check takes all calls of a function together, and the message names
  them. Checking each call on its own would give a function one result per caller.
- C pointers, `CFn` and slices from `c.slice_from` are refused (E304), and so is
  every `extern "C"` function (E305), until declarations can say more
  (question 6).
- The host tokens say themselves what tasks may share: `impl Shareable` in
  `core/host.crk`, today for `DirectoryAccess` and `AnywhereAccess`. The other tokens are lent to one task,
  by `ref` too.
- Not built: `Buffer(Task(T))`, `chunks_mut` parts, and shared `atomic.AtomicCell`
  views, whose stores still take `mut`.
- The dynamic lend check of the interpreter (P16) is not built. The interpreter
  runs a task at its spawn, so it can only see what the checker sees.

These codes sit in E300-E309 because every E2xx block is owned: E210-E219 C
interop, E220-E239 traits, E240-E249 handles, E270-E279 context sets,
E290-E299 collection imports. E250-E269 and R020-R029 belonged to the
superseded D4 design; they stay unassigned so that no old fixture or note
changes meaning. The unsafe model's raw access traps take R030-R039
instead. E308 is reserved for the error-path rule of section 2.5.

Every `spawn` argument is classified. This is the only new static analysis;
it reuses binding origins and root exclusivity.

| Argument | Rule | Effect on the parent until the scope ends |
| --- | --- | --- |
| Copyable scalar, record or enum of scalars | copied | none |
| Owner passed with `move` | transferred to the task | binding is dead (existing move rule) |
| Read-only view (`[]T`, `str`) | shared with any number of tasks | the root is read-only; writing it is E172 |
| Read-only view whose type contains `atomic.AtomicCell` | shared with any number of tasks; atomic operations through any of the views are allowed (`docs/atomics-design`, docs/design/atomics-design.md section 4) | the root is read-only for non-atomic writes (E172) |
| `mut` argument, including `mut Arena` | lent to exactly one task | the root is locked; any parent use or second lend is E172 |
| Capability value marked shareable | copied | none |
| Capability value not marked shareable | lent to exactly one task, like `mut` | locked |
| `task.Cancel` | copied | none |
| `task.Scope` (nested spawn into the same scope) | shared | none |
| `Slab`, `Pool`, `Box` (default domain) | owners: `move` or `mut` lend | as the owner rows |
| `Handle(T)` | copied; checked on every use | none |
| `Id(T)` | only beside a lend of its slab in the same `spawn` | as the slab's lend |
| Disjoint `mut` parts made by the library, such as `views.split_mut` ([design](parallel-parts-design.md)) | each part lent to one task | the whole root is locked |

The last four rows come from D4 and the registry's item 6 ("D4's type table
has no rows for D2 and D3 types"). Disjoint mutation of one buffer is only by
`chunks_mut` iteration in the first slices, where each iteration binding is a
distinct root; proving two explicit ranges disjoint is a later slice (from
D4, "Checking rules", item 2). A spawned generic function is checked after
specialisation, like any call (from D4).

Rejected, with proposed diagnostics:

| Code | Case |
| --- | --- |
| E300 | `spawn` outside a `task_scope` block, or naming a scope that is not in lexical scope |
| E301 | `spawn` of anything but a direct call to a named function (a generic function parameter resolved by specialisation is such a call, section 2.2) |
| E302 | the spawned function declares `using C`: a task does not inherit `with` bindings |
| E303 | a `Task(T)` handle or a `task.Scope` escapes its block (returned, stored in an outer binding, captured by `defer`) |
| E304 | an argument that is neither copyable, moved, a read-only view, an exclusive `mut` lend nor a capability |
| E305 | a spawned function reaches an `extern "C"` function that is not declared safe for concurrent calls |
| E306 | a `task_scope` expression whose result is ignored (existing ignored-error rule, restated for the new form) |
| E307 | `return`, `break` or `continue` leaving a `task_scope` block |
| E308 | reading a place lent `mut` to a task of a failed scope before restoring it, on the `catch` path (section 2.5; reserved, specified in C2) |

`crank_lang/semantics/task_loans.py` records the roots that each spawn lends, and
`crank_lang/semantics/origins.py` checks every later statement against them in
`check_read` and `check_write`.

A returned owner comes back through `task.join`. If it was allocated in a
lent arena, the existing arena provenance rules tie it to that arena, which
by construction outlives the scope. (D4 instead rejected any arena provenance
crossing a task, its E260, because its arenas could not be lent at all.)

### 2.5 Places lent `mut` to a failed scope (from D4, decision D4-4)

When a scope fails, a task that was cancelled or failed may have stopped
half-way through writing a place lent to it `mut`. Its contents are valid
values but depend on the schedule. If the parent `catch`es the scope's error,
reading such a place before restoring it is rejected (proposed E308).
"Restoring" is defined per type (P2), because not every lent place can be
assigned:

| Lent place | Restored by |
| --- | --- |
| `mut Arena` | `arena_reset(mut arena)`, or the arena's destruction at the end of its block. An arena is opaque and cannot be assigned |
| `mut Buffer(T)` and other default-domain owners | a clear, or an overwrite of the whole value |
| scalar, record or enum place | an assignment |

Values a failed task allocated in a lent arena are unreachable after the
reset by the existing arena provenance rules, so no new rule is needed for
them. On
the success path every task ran to completion and nothing is restricted. The
soundness argument goes into SPEC.md before slice C2 lands.

## 3. Capabilities and allocators

Phase 2 turns `IO {}` from an empty marker into real host capabilities. This
design depends on only three properties of that work:

1. A capability is a **value** that can be passed as an ordinary argument.
2. A program receives its capabilities at its entry point from the embedder
   and cannot construct one. (Constructing a lexical marker must never grant
   a host right; see [resource profiles](../reference/resource-profiles.md).)
3. Each capability type states whether it is shareable between tasks.

Consequences for tasks:

- **No inheritance.** A task sees exactly its arguments. `with C = ...`
  bindings in the spawning function are not visible in the task (E302 if the
  function asks for one). Reading a function's `spawn` lines tells a reviewer
  or an agent every authority each task holds.
- **Attenuation is a value operation.** To give a task less, pass less:
  `fs.read_only(files)`, `fs.subtree(files, root)`. This is library design
  for phase 2/3; the task model only requires that results are capabilities.
- **The executor is a capability.** `base:task` provides
  `task.sequential()`, which needs no host right. `core:thread` builds a
  `task.Executor` from a Host thread capability:
  `thread.pool(host_threads, worker_count, max_queued, mut pool_arena) -> mem.Error!thread.Pool`. A
  library that takes `executor: task.Executor` cannot create threads unless
  its caller handed it one that can.
- **Allocators.** There is no per-task default arena and no task-local
  allocator. A task that allocates in an arena receives `mut arena: Arena` as
  an exclusive lend (section 2.4), so one arena is never bumped from two
  tasks. The bookkeeping of a parallel executor (task records, per-task
  stacks, result slots) comes from the arena given to `thread.pool`, and its
  exhaustion is the ordinary `allocation failed` error at `try spawn`.
  `max_queued` is an explicit argument with no default (P15): it bounds the
  queue, and a `spawn` that finds the queue full runs the task on the caller
  (section 2.2).
- **Interface lock 6 needs an amendment.** [docs/design/design-order.md](design-order.md)
  lock 6 says an `Arena` stays on the task that created it. Lending
  `mut arena` to one task contradicts its wording, not its purpose: the arena
  is never bumped from two tasks, never moves (D4-3 holds), and outlives the
  task because the scope joins first. Recommendation: amend lock 6 to "an
  arena never moves to another task; it may be lent `mut` to exactly one task
  for the rest of the scope". Until the owner accepts that, slices C1 to C3
  need not wait: under strategy A the lend is an ordinary call, and C4
  (the first parallel slice) is the one that must not start without it.
- **Memory bound.** Pool stacks, task records and (on Wasm) the shared
  memory maximum all count against the one `--memory-limit`; there is no
  per-thread or per-task limit flag.
- **The process/instance allocator** (`system_allocator()`) stays
  usable from tasks. It only needs to be thread-safe in artifacts that link a
  parallel executor (section 5).
  Under strategy B it is the only mutable memory that tasks share without a
  lend (P1), so every default-domain allocation in a task takes the shared
  allocator lock. A task that allocates heavily should be given one lent
  arena of its own.
- **`print`** keeps its capability-free diagnostic behavior. Under a parallel
  executor each call is delivered whole, in an unspecified order relative to
  other tasks.

## 4. Cancellation

### 4.1 Semantics

- Each scope owns one cancellation flag, which also records the cause
  (not cancelled, explicit, deadline). `task.cancel_token(scope)` returns a
  copyable `task.Cancel` that reads it. The token is passed as an explicit
  argument; a function without a `task.Cancel` parameter cannot be cancelled
  from inside and cannot observe cancellation.
- `task.never_cancelled() -> task.Cancel` returns a token that is never
  cancelled (P12). It reads a constant, needs no scope and no capability,
  and is the only way to obtain a token other than
  `task.cancel_token(scope)`. It is how code with no scope, such as `main`,
  calls a cancellable function:
  `try checksum(files, path, mut scratch, task.never_cancelled())`. Code
  that wants a token it can actually cancel from `main` opens a
  `task_scope` there. The name is easy to search for in review.
- `task.request_cancel(scope)` sets the flag. So does a `fail_fast` failure,
  and an error leaving the block body. The first request records its cause
  and later requests change nothing; the flag never clears.
- A nested scope is created with the parent token when the caller wants
  cancellation to propagate inward: `task.scope_under(executor, policy, cancel)`.
  Propagation is downward only; a child scope cannot cancel its parent
  except by returning an error.
- **Cancellation points are explicit calls.** `task.check(cancel) -> task.Error!void`
  fails with the scope's cancellation error: `task cancelled`, or
  `deadline exceeded` when a deadline set the flag. Blocking or suspending library
  operations take the token through a derived capability,
  `try fs.cancellable(files, cancel)`, and fail with the same error. There are
  no hidden cancellation points: every one is at a `try` in the source.
- A task that has not started when the flag is set never runs; its handle
  joins as the scope's cancellation error. Moved arguments of never-started
  tasks are dropped in spawn order (P3): under strategy A at the `spawn`
  line, under B and C no later than the closing brace, lowest spawn index
  first.
- Deadlines are cancellation requests made by a clock capability:
  `time.cancel_after(scope, clock, span)` with a `time.Duration`. No deadline exists without
  a clock argument.
- **A deadline is distinguished from an explicit cancel** (P13). Deadline
  expiry has its own reserved error, `deadline exceeded`, tested with
  `task.is_deadline(error)`. `task cancelled` is kept for
  `task.request_cancel`, a `fail_fast` failure, an error leaving the block
  body, and cancellation inherited through `task.scope_under`. Which of a
  deadline and an explicit request comes first depends on time, so a
  fixture that uses both is not schedule-independent (section 5.4).
- **Cleanup is not cancellable** (P14). A `defer` or error path that must
  complete (a flush, a close) uses the original capability, never the one
  derived with `fs.cancellable`; otherwise the cleanup would fail with the
  cancellation that triggered it. Fixture: a cancelled task flushes in a
  `defer`.
- **No preemption** (P8). A preemptive check costs something on every call
  or loop back-edge of every program, and the asynchronous form is not
  available on Wasm (Go 1.14's asynchronous preemption excludes `js/wasm`
  [G4]), so it would break goals 5 and 6. Instead, `core:` loops
  over unbounded input check the token once per chunk, not per element.

### 4.2 Checked failure

| Event | Result |
| --- | --- |
| Task observes cancellation | ordinary error `task cancelled`; defers and owner drops run on propagation as for any `try` |
| Task ignores cancellation | it runs to completion; the scope waits. Cancellation is a request, never a kill |
| Task never reaches a cancellation point, or blocks in a non-cancellable operation | its scope waits forever. This is the form a Go goroutine leak takes here (P6): a visible hang at one closing brace, not a silent leak. Found by a compile-time warning from the function-effects framework (a spawned function that takes a `task.Cancel` parameter and contains a loop with no cancellation point reachable in its body), and in the interpreter by the `steps` budget, which reports the spawn line of the task that exhausted it |
| Deadline expires | as cancellation, with the error `deadline exceeded` (section 4.1) |
| Task catches `task cancelled` and returns success | allowed; the value is delivered if joined, otherwise dropped |
| Task returns its own error | per policy, section 2.3 |
| Task traps (bounds, overflow, failed assertion) | the whole program or instance aborts, exactly as a trap does today. Traps are not converted into task errors and sibling cleanup does not run. Recovery is the embedder's job (P4): discard the instance and instantiate again. There is no in-language supervisor or restart |
| `spawn` cannot obtain executor storage | `try spawn` fails on that line with `allocation failed` and the task does not run; cannot happen with the sequential executor |
| `spawn` finds the run queue at `max_queued` | not a failure: the task runs on the caller at the `spawn` line (P15) |
| A call to a function with the `suspends` effect cannot obtain its frame | the call fails on its own line with `allocation failed`, at its `try` (P10, section 5.3) |
| `task.join` on a handle from another scope | impossible by E303 |

Because cancellation only surfaces at `try`, the "cancel-safety" hazard of
dropping a half-finished operation does not exist: a function is never
abandoned between two statements.

Error values are strings today. `task cancelled` is a reserved message, and
`task.is_cancelled(error) -> bool` is the supported test; `deadline exceeded`
and `task.is_deadline(error)` are reserved the same way. If typed errors land
before phase 4, these become two variants instead; nothing else changes.

## 5. Lowering

There are three execution strategies. Each is selected by which executor
value the program constructs, so an unused strategy is not linked.

| Strategy | Tasks run | Needs | Purpose |
| --- | --- | --- | --- |
| A. Sequential | to completion, at the `spawn`, on the caller's stack | nothing | reference semantics; every backend; Wasm without threads; freestanding |
| B. Parallel | on pool threads | OS threads, or Wasm threads | CPU parallelism |
| C. Suspending | interleaved at suspension points | resumable frames | many concurrent waits on one thread |

Strategy A is a legal schedule of B and C. That is the parity argument: a
program whose result does not depend on the schedule gives the same result
under all three, and the differential suite runs A on all four backends.

### 5.1 Strategy A on all four backends

`spawn scope, f(args)` lowers to: load the scope flag; if set, store
`task cancelled` in the handle; otherwise call `f` directly and store its
`E!T` in the handle. `Task(T)` has the layout of `E!T`. `task.join` is a move of
that value. Under strategy A the scope record is one plain flag byte (holding
the cause), one policy byte and the selected-error slot in the enclosing
frame. That size holds for strategy A only (P14): under strategy B the flag
is an atomic byte and the record also carries the count of unfinished tasks
and the condition variable of section 5.2, and C5 adds a wake descriptor. The closing brace lowers to the
existing structured-exit cleanup plus the selection in section 2.3.

| Backend | Work |
| --- | --- |
| Interpreter | a scope object and eager calls in `crank_lang/interpreter/runtime.py`; tasks share the one `steps` budget (from D4); it is the oracle |
| Native C | plain C locals and a direct call; no new runtime header |
| Clang Wasm | same emitted C |
| Direct Wasm | a frame slot and a direct `call`; no new imports, no new section |

No stack switching, no threads, no allocation, and no host contract change.

Compiler work shared by every strategy (from D4, "Lowering" and "Checking
rules"): IR nodes `task_scope`, `spawn` and `join` in `crank_lang/ir/ir.py`,
`crank_lang/ir/ir_verify.py` and `crank_lang/ir/immutable_ir.py`; `crank_lang/semantics/liveness.py` treats the closing brace
as a use of every lent root and every `Task`; `crank_lang/semantics/function_effects.py` adds the
three nodes to `_KNOWN_NODES` (it fails closed on unknown nodes) and gains a
`may_spawn` flag. Strategy B also needs, per spawned callee signature, a
synthesised frame record and thunk `fn thunk(frame: mut Frame)`, generated
the way `Lowerer.specialize` generates functions.

### 5.2 Strategy B

**As built (C4).** The native pool is not a library over pthreads. The compiler
submits a batch of consecutive spawns, whose records are locals of the caller:

- The executor is a value, `task.sequential()` or `task.parallel(host)`, of type
  `task.Executor`. It borrows the `Host` as `time.monotonic(host)` does, so there is
  no new token and no change to the layout of `Host`. A library that takes an
  executor cannot make one, and `[permissions]` names the right `threads`.
- The build sets the number of threads, `--threads N`, not the program. There is
  no `thread.pool(workers, max_queued, arena)`, because nothing is left for its
  arguments: the records need no arena, and a full queue of 256 runs the task on
  the caller, as question 8 decides.
- A task with an effect that others can see runs on the caller, in order. So the
  parallel result is the sequential one by construction, also what a task wrote to
  a `mut` argument when another one failed. E308 (section 2.5) has no case left.
- Under `fail_fast` a task that can fail, and those after it, stay on the caller.
  `join_all` is the policy for tasks that can fail and should run together.
- The caller never runs beside its tasks: any statement that is not a spawn first
  waits for the batch.
- A pooled task may open scopes of its own; their tasks go to the same queue, and a
  waiter runs its own unstarted tasks, so nested scopes cannot deadlock.
  `crank effects FILE` lists each spawn with the tasks beside it or the reason that
  the caller runs it.

There is no `thread.pool` API: the executor is `task.parallel(host)` and the
thread count is `--threads`. The nested-scope slice adds one benchmark, many tiny
tasks on all cores. If time per task grows steeply with cores, the central queue
is the bottleneck, and a signal-tree executor may be offered as a second
executor behind the same `task_scope` interface. Nothing is built before that
number. A cache-line padded type uses the field alignment attribute
`align(N)` (SPEC.md "Field alignment"), which takes any power of two, not a
fixed 64, because adjacent-line prefetchers need 128 bytes of separation. Heap
blocks stay 16-byte aligned, so such a type cannot yet be a `Buffer` element.

Not built, and open: tasks that print or do I/O on threads, the million-task and
`par-checksum` measurements of the C4 row, and everything for Wasm (C6), where
tasks stay sequential.

The text below is the original proposal.

**Native.** `core:thread` wraps pthreads behind the Host thread capability:
a fixed pool, a mutex-protected run queue, and one condition variable per
scope for "all tasks ended". `spawn` copies the classified arguments into a
task record from the pool arena. Scope exit helps run queued tasks of its own
scope before blocking, so a pool of one worker cannot deadlock on nested
scopes. Required runtime changes, compiled only into artifacts that reference
`core:thread`: the `live_allocations()` counter and the
[identity token](../reference/identity-tokens.md) counter become atomic; the arena slot
table takes a lock on create and destroy (bumping stays lock-free because an
arena is lent to one task). `malloc`/`free` are already thread-safe.

The scope flag is an atomic byte under B, set by compare-and-exchange so
that the first cause wins (P14). A pool worker blocked in a system call is
not replaced (P11), so `worker_count` blocking tasks stop all compute
tasks; sizing the pool is the caller's decision until C5/C7. The pool has
one run queue. A per-worker queue or work-stealing executor is justified
only by a measured queue-contention number (C4 exit), and would land as
another `core:thread` constructor, not as a language change.

For cancellable blocking I/O (C5) a flag cannot wake a thread blocked in the
kernel, so each scope that uses it owns a wake descriptor polled together
with the file descriptor (an eventfd or pipe, or an equivalent). The
descriptor is acquired by `try fs.cancellable(files, cancel)`, which is
therefore error-valued: failing to obtain it is a failure on that line, not
at the later read.

**Clang Wasm.** Wasm threads means a shared linear memory, atomic
instructions and one engine thread per worker, started by the host (Web
Workers, Node `worker_threads`, or wasi-threads). It needs
`-pthread`/`--shared-memory`, a per-thread shadow stack and TLS area, a lock
in the instance allocator, and, in browsers, cross-origin isolation for
`SharedArrayBuffer`. The host contract gains a "start worker with this
entry and argument" import; the no-reentry guard becomes per thread. Each
worker instantiates the same module on the shared memory, so Wasm globals
(shadow stack pointer) are per thread without extra TLS work (from D4). The
shared memory's maximum is derived from `--memory-limit`. Thread creation
through a host import is a recorded departure, wasi-threads shape (decision
D4-5).

**Direct Wasm.** Needs atomic opcodes and the shared-memory flag in the
encoder, a lock in `crank_lang/backends/direct_wasm/wasm_allocator.py`'s free list, and per-thread shadow
stacks. This is the largest item in the phase and is scheduled last.

**Wasm without threads.** A `thread.Pool` cannot be constructed because the
host grants no thread capability; `thread.pool` returns an ordinary error and
programs fall back to `task.sequential()` explicitly. There is no silent
downgrade inside the runtime.

**Interpreter.** Runs strategy B as strategy A, optionally with a seeded
permutation of ready tasks at scope exit to flush out schedule dependence.
Under strategy C the same seeded permutation chooses among ready tasks at
every suspension point (P8).

### 5.3 Strategy C: suspension and stack switching

Strategy C matters once a task can wait (sockets, timers, component async
calls in phase 5) and thousands of waits must share one thread. A waiting
task needs its frames kept alive off the running stack. The options:

| Mechanism | Native | Clang Wasm | Direct Wasm | Cost and risk |
| --- | --- | --- | --- | --- |
| IR state-machine transform of functions that may suspend | yes | yes | yes | compiler work once, in the shared IR; frames become records in an explicit arena; larger code for transformed functions only |
| One stack per task, switched in assembly | yes | no | no | per-target assembly; stack size must be chosen; guard pages need the OS |
| Wasm stack-switching proposal (`cont.new`, `suspend`, `resume`) | n/a | only if the toolchain emits it | emit directly | not yet available in all engines; re-verify the proposal phase and engine support at slice entry |
| JS Promise Integration | n/a | yes | yes | suspends the whole export call into a JS promise; JS hosts only, so not a portable base |
| Binaryen Asyncify | n/a | yes | no (post-link tool) | whole-module rewrite; code size and speed overhead on every instrumented function |
| One OS thread per waiting task | yes | with threads | with threads | simplest; memory per waiting task is a full stack |

Recommendation: the **IR state-machine transform** is the portable base, and
it is driven by an inferred `suspends` effect in the same framework as
[function effects](../reference/function-effects.md). A function is transformed only if it
transitively reaches a suspending library primitive, and those primitives
require a suspending capability argument, so the effect is visible in
signatures without an `async` keyword. Frames of suspended tasks live in the
arena passed to the suspending executor. Wasm stack switching is then an
optional lowering for Direct Wasm that must beat the state machine under the
count gate to be adopted.

Rules that follow from frames being records in an arena:

- **Fairness** (P8): a task runs until it suspends. There is no time slice
  and no preemption, so a task that computes without suspending delays every
  other task of that executor. Compute-heavy work belongs on a strategy B
  executor.
- **Calls to suspending functions are fallible** (P10): acquiring the frame
  can fail, so a function with the `suspends` effect must be error-valued
  (`E!T`), and the failure is `allocation failed` at the `try` of the call
  (one failure rule). A function with the effect that returns plain `T` is
  rejected with a diagnostic assigned in C7. Nothing is stored in the task
  and reported at a later resume.
- **Recursion** (P10): a recursive function with the `suspends` effect is
  rejected with a diagnostic in C7, because its frame record would have no
  static size. It may be lifted later with an explicit per-activation frame
  from the executor arena.

Host contract: suspension needs a new export, `resume(task, status)`, and a
relaxation of the rule that public entry wrappers reset the guest shadow
stack ([host ABI](../../HOST-ABI.md)). Both are specified when that slice
starts. Strategy C is **not** required for the phase 4 roadmap exit and can
follow phase 5 planning.

### 5.4 Parity

- The differential suite (interpreter, native, Clang Wasm, Direct Wasm) runs
  every task fixture under strategy A and compares results, output bytes and
  `live_allocations()` as today.
- Strategy B fixtures must be schedule-independent by construction (results
  joined in spawn order, no `print` from tasks) and are compared with their
  own strategy A result.
- Under strategy B with `fail_fast`, which higher-index siblings were
  cancelled before failing on their own is schedule-dependent, but the scope
  result is not: the lowest-index task that fails on its own is never
  cancelled (section 2.3), so its error is selected under every schedule.
  What may differ is side effects of the cancelled tasks, which section 2.5
  makes unreadable on the error path.
- Wasm atomics are sequentially consistent only; any weaker ordering the
  runtime uses natively is a valid refinement, so the Wasm backends use
  `sequentially_consistent` throughout (from D4).
- The interpreter runs a dynamic lend check on every task fixture (P16):
  each write records its task, and a write to a place neither owned by nor
  lent `mut` to that task is an internal error. It is a test oracle for the
  spawn classification of section 2.4, not a user-facing feature and not a
  substitute for the static rules.
- Join order at the closing brace and drop order of never-started tasks
  (sections 2.2 and 4.1) are fixed in spawn order so that they are the same
  on every backend and strategy; a fixture checks both on four backends.

## 6. Zero cost when unused

Claims, each with the check that enforces it. None is measured yet.

| Claim | Check |
| --- | --- |
| A program with no `task_scope` produces byte-identical emitted C and Wasm | SHA-256 of artifacts for the benchmark programs, base against candidate, same options |
| No executed-instruction increase on existing programs | `python3 tools/bench/bench_changed.py --base origin/dev --candidate HEAD --samples 1 --max-count-increase 1` |
| No thread runtime in artifacts that do not import `core:thread` | native: no `pthread_` symbol in `nm` output; Wasm: no shared-memory flag, no atomic opcodes, import section unchanged |
| Allocator and counters are atomic or locked only when `core:thread` is linked | the two checks above plus an emitted-C diff of the runtime headers |
| No state-machine transform of functions without the `suspends` effect | emitted function bodies byte-identical for a fixture that mixes both kinds |
| No incremental-reuse regression | the existing edit-reuse benchmark shows no new re-check for an edit in a module without tasks |
| Strategy A costs a flag test and a result store per spawn | `tools/profiling/wasm_instruction_profile.py` on the fan-out benchmark against a hand-written loop of direct calls; target, not measured: at most 12 added Wasm instructions per spawn |

There is no scheduler, no task-local storage, no hidden token parameter and
no polling loop in a program that does not ask for them. A cancellation check
exists only where the source calls `task.check` or a cancellable capability.

## 7. Comparison

| | Crank (proposed) | Go | Rust async | Zig | Odin |
| --- | --- | --- | --- | --- | --- |
| Task lifetime | bound to a lexical scope; always joined | unstructured `go`; `errgroup`/`WaitGroup` by convention | unstructured `spawn` in executors; `std::thread::scope` is structured for threads | `std.Io` groups and explicit await/cancel of each future | unstructured `core:thread`; manual join |
| Capabilities | explicit arguments; nothing inherited | ambient (any goroutine can open files) | ambient | I/O through an explicit `Io` value passed like an allocator | ambient, plus an implicit `context` |
| Allocator | explicit `mut Arena` lent to one task | GC, shared heap | global allocator; `Send` bounds on what moves | explicit `Allocator` argument | implicit `context.allocator`, set up per thread |
| Cancellation | cooperative flag; explicit token; surfaces as `E!T` at `try` | `context.Context` by convention; goroutines cannot be stopped | dropping a future at any `.await`; "cancel safety" is a per-function property | cancel request surfaces as an error at I/O calls | none in the library; manual flags |
| Data races | rejected statically by ownership plus spawn argument classes | possible; race detector at run time | rejected statically (`Send`/`Sync`) | possible | possible |
| Function colouring | none in syntax; inferred `suspends` effect, visible through capability parameters | none | `async fn` / `.await` | none in syntax; chosen by the `Io` implementation | none |
| Suspension mechanism | sequential first; state machines for suspending functions later | runtime-managed growable stacks, preemptive | compiler state machines, poll-based | implementation of `Io`: threads or evented with stack switching | OS threads only |
| Cost when unused | none; artifact identical | runtime scheduler and GC always present | none | none | none |
| Wasm without threads | same semantics, sequential | single-threaded scheduler in the runtime | single-threaded executors | depends on the `Io` implementation | not addressed |

What is taken from each:

- **Go:** nothing structural. `errgroup`'s "first error cancels the rest" is
  the `fail_fast` policy, made part of the scope and made deterministic by
  spawn order.
- **Rust:** `std::thread::scope` is the direct model for lending borrows to
  tasks that provably end before the scope does. Rejected: cancellation by
  dropping at any await, `'static` bounds on spawn, and syntactic colouring.
- **Zig:** I/O and concurrency as an explicitly passed interface, with
  cancellation as an error. This matches the owner decision on explicit
  capabilities. Difference: Crank checks sharing statically and bounds every
  task by a scope. (Zig's `std.Io` design is recent; re-read it at slice entry
  rather than relying on this summary.)
- **Odin:** the `base:`/`core:` split and the idea that threads are a library
  over the OS. Rejected: the implicit per-thread `context`.
- **Erlang/OTP** (see [docs/design/concurrency-lessons.md](concurrency-lessons.md)):
  `rest_for_one` [E2] is prior art for cancelling only higher spawn indexes,
  and behaviours show that patterns belong in the library. Rejected:
  per-process heaps with copied messages (static lending replaces them),
  mailboxes and selective receive, preemption by reduction count,
  supervisor restart inside the language, untrappable kill, and hot code
  loading.

## 8. Slice plan

Every slice ships differential fixtures on all four backends, rejection
fixtures for its diagnostics, a benchmark under the count gate, and the
section 6 checks. Numeric targets are targets, not measurements.

| Slice | Scope | Depends on | Measurable exit |
| --- | --- | --- | --- |
| C0 | This document reviewed; open questions in section 9 decided | nothing | decisions recorded in ROADMAP.md "Decisions" |
| C1 | `base:task` with strategy A: `task_scope`, `spawn`, `join`, policies, scope result selection, E300-E303, E306 and E307 | nothing (no Host capability needed) | all task fixtures agree on four backends; every E30x in scope has a rejection fixture; artifacts of existing benchmark programs byte-identical; count gate passes with zero increase; a `tasks-fanout` benchmark is added and within the per-spawn target of section 6; a fixture fixes the spawn-order join at the closing brace on four backends (P3) |
| C2 | Cancellation: `Cancel`, `check`, `request_cancel`, `scope_under`, cleanup under cancellation | C1 | fixtures cover each row of section 4.2 on four backends; `live_allocations()` is 0 after every cancelled fixture; sanitizer fixtures clean; the missing-cancellation-point warning has accept and reject fixtures and the interpreter's `steps` budget reports the spawn line of the task that exhausted it (P6); executed instructions between consecutive cancellation points are reported for `tasks-fanout`, so cancellation latency has a number (P8); a fixture fixes the drop order of never-started tasks (P3); `task.never_cancelled` and the cleanup-in-`defer` fixture pass on four backends (P12, P14) |
| C3 | Spawn argument classification (E304), lend and freeze locking of parent roots, `Buffer(Task(T))` fan-out | C1 | one accept and one reject fixture per row of the section 2.4 table; no change to diagnostics of existing rejection fixtures; the interpreter's dynamic lend check is on for every task fixture (P16) |
| C4 | Native strategy B: `core:thread` pool behind a Host thread capability, atomic counters, E305 | C2, C3, phase 2 capabilities, lock 6 amended (section 3) | ThreadSanitizer clean on all task fixtures; strategy B result equals strategy A on every schedule-independent fixture over 200 runs; no `pthread_` symbol in artifacts that do not import `core:thread`; `par-checksum` (from D4: checksum a generated buffer in chunks, fold in spawn order; ports in C pthreads, Rust `thread::scope`, Go, Zig) pool-of-4 summed per-thread instructions (`perf_event_open` with inherit) within +1% of strategy A plus a fixed per-task budget; wall time at least 3x faster on 4 workers (secondary evidence); `par-alloc` (each task allocates in the default domain) reported next to the same program with per-task arenas, so the cost of the shared allocator lock is a number (P1); `tasks-fanout` under the pool with small tasks reports summed instructions per spawn as the queue-contention number (P11); a million-task fan-out reports peak memory and instructions for caller-runs at `max_queued` against an unbounded queue that fails with `allocation failed` (P15) |
| C5 | Deadlines and cancellable blocking I/O on native | C4, phase 2 clock and file capabilities | a task blocked in a read observes cancellation through the per-scope wake descriptor (P14) within 10 ms (target, not measured) in a fixture; `deadline exceeded` and `task cancelled` are distinguished in fixtures (P13); no fixture leaks a file descriptor, including the wake descriptor |
| C6 | Clang Wasm strategy B under a threads-capable host; then Direct Wasm atomics, allocator lock, per-thread shadow stacks | C4 | same fixtures as C4 under Node workers on both Wasm backends; module without `core:thread` has unchanged import section and no shared-memory flag; ThreadSanitizer does not cover Direct Wasm, so its replacement is the C4 fixtures over 200 runs under a threads-capable engine plus a stress fixture for the allocator lock (P16) |
| C7 | Strategy C: `suspends` effect, IR state machines, `resume` host export | C2, phase 5 planning | 10,000 concurrently suspended tasks complete in one thread on four backends; bytes per suspended task reported by the benchmark; functions without the effect emit byte-identical bodies; recursive and non-error-valued functions with the effect have rejection fixtures, and frame exhaustion fails at the `try` of the call in a fixture (P10); baselines for bytes per suspended task: Go's minimum goroutine stack of 2048 bytes [G3] and Erlang's 327 words for a spawned process [E4] |
| C8 | Optional: Wasm stack-switching lowering in Direct Wasm | C7, engine support | adopted only if the count gate shows fewer weighted instructions than C7 on the suspension benchmark |

Roadmap exit for phase 4 ("structured tasks with cancellation on all four
backends") is met at **C3**. C1 to C3 need no Host capability and could start
before phase 2 completes. C4 onward is parallelism and suspension on top of
unchanged semantics.

## 9. Open questions, with a recommendation each

1. **Is `spawn` error-valued?** Decided by the one failure rule: yes,
   `E!Task(T)`, written `try spawn` (section 2.2). Storing an enqueue failure
   in the handle would be deferred failure.
2. **Token through derived capabilities or an extra parameter on every
   blocking function?** Recommended: derived capabilities
   (`try fs.cancellable(files, cancel)`), so library signatures do not double.
3. **Should `fail_fast` be the only policy?** Recommended: keep both and keep
   the argument mandatory; a hidden default contradicts the naming rule.
4. **Typed errors before phase 4?** Recommended: do not block on it; reserve
   the `task cancelled` message and `task.is_cancelled` now.
5. **Per-join unlocking of lent roots.** Built with C3 (section 2.4): a join
   that runs for certain ends the loans of its task.
6. **Marking `extern "C"` functions safe for concurrent calls (E305).**
   Recommended: an explicit marker on the declaration, designed with phase 5
   interop; until then spawned functions may not reach any `extern` under
   strategy B.
7. **Where strategy C goes relative to phase 5.** Recommended: decide after
   C3, when WASI and Component Model async requirements are concrete.
8. **What does `spawn` do when the executor's queue is full?** (P15)
   Decided: **caller-runs**. `thread.pool` takes an explicit `max_queued`;
   a `spawn` that finds the queue at that limit runs the task on the caller
   at the `spawn` line, which is the strategy A schedule and so already
   legal. It bounds memory, cannot deadlock and leaves the scope result
   unchanged. It is not a deferred or hidden failure, because nothing
   failed: the task runs. The one real failure, no storage for the task
   record, stays `allocation failed` at `try spawn`. Rejected: failing
   every over-limit `spawn` (turns back-pressure into an error each caller
   must loop on). The C4 million-task measurement confirms or reopens this.
9. **Channels under the sequential executor.** (P7) Decided for the later
   `core:sync` slice: a send or receive that cannot complete under the
   current executor is a **checked error at the `try` of that call**, on
   every strategy, replacing D4's deadlock trap R020. The same source then
   runs under strategy A, and no failure is deferred or turned into a trap.
   Rejected: requiring a non-sequential executor for channels (breaks goal
   5 on Wasm without threads).
10. **Generic function parameters at `spawn`.** (P5) Decided: accepted when
    specialisation resolves the parameter to a named function (section 2.2).

## 10. Relation to the superseded design (D4, `docs/design-concurrency`)

The owner decisions of 2026-12-10 on D4 (docs/design/design-order.md section 5) are
carried over where the newer model keeps their substance:

| D4 point | Here | Reason |
| --- | --- | --- |
| D4-1 threads first, no `async` keyword | kept: strategy B before C; C uses an inferred `suspends` effect, not a keyword, and is after the phase 4 exit | same conclusion; revisit with WASI 0.3 evidence |
| D4-2 tasks borrow from the enclosing scope, shared or `mut` to one task | kept (section 2.4) | lexical scope joins first, so origins prove it with no annotation |
| D4-3 an arena never moves to another task | kept; lending `mut` to one task is new and needs lock 6 amended (section 3) | explicit allocators are passed as arguments, so a task must be able to receive one |
| D4-4 `mut`-lent places unreadable on the error path | kept as section 2.5, E308 | schedule-dependent contents |
| D4-5 Wasm thread creation by host import | kept (section 5.2) | thread creation is not standardised |
| D4-6 `Spawn` minted from `Host` | kept in substance: `thread.pool(host_threads, ...)` is the only parallel executor; `task.sequential()` grants nothing | lock 2 |
| D4-7 atomic arithmetic wraps | deferred with atomics | atomics are not in phase 4 here |
| `fail_fast` cancels only higher spawn indexes | kept (section 2.3) | makes the scope result schedule-independent |
| Scope-long loans in `crank_lang/semantics/origins.py`, `chunks_mut` disjoint parts, D2 type rows, IR frame/thunk synthesis, `_KNOWN_NODES`, sequentially_consistent on Wasm, per-instance Wasm globals, `par-checksum` gates | kept, cited inline | sound and independent of the surface syntax |
| `scope` requiring `using Spawn` (E251), hidden context copied into tasks | dropped | no implicit capability context (owner decision); the executor is an argument, so X1 is not a prerequisite |
| `return` out of a scope after an implicit join | dropped; E307 | the selected error would have nowhere to go |
| Arena provenance never crosses a task (E260) | dropped | a lent arena outlives the scope, so returned owners are sound |
| SPSC channels, Wasm threads build profile (E259), deadlock trap (R020); `Atomic(T)` with orderings (E256-E258) is superseded by `atomic.AtomicCell(T)` in `base:atomic`, merged by #122 (docs/design/atomics-design.md, E760-E769) | channels, the profile and the trap are deferred to a later `core:sync` slice with its own evidence. Constraints recorded now (P7): channel ends are distinct owners (dropping the sender closes the channel; there is no send after close and no `nil` channel); capacity and arena are explicit arguments; there is no `select` and no random choice; a send or receive that cannot complete under the current executor is a checked error at its `try`, which replaces R020 (section 9, question 9) | phase 4 exit needs neither; `task.join` with helping cannot deadlock, and without channels no program needs a second runnable task. D4's Kahn-network argument (scopes, joins and SPSC channels are schedule-independent) is the starting point for that slice |
