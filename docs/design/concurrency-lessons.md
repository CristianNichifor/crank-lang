# Concurrency lessons from Erlang/OTP and Go

Status: built.

- Built: its edits P1 to P16 were accepted into [the concurrency design](concurrency-design.md),
  whose status says which of them are in the compiler.

Research and design review, 2026-12-10, without code. It reviews the concurrency design as of
98f9f25 against Erlang/OTP and Go. Nothing here is measured. Numbers quoted from other systems are
theirs, with the source.

Source marking: a claim followed by a reference such as [E3] was checked
against that primary source on 2026-12-10 (list in section 6). A claim
marked **(unverified)** is from memory and must be re-checked before it is
relied on.

Each lesson ends with a verdict for Crank:

- **adopt**: take it as it is;
- **adapt**: take the idea, change the mechanism;
- **reject**: do not take it, with the reason.

Reasons refer to Crank's goals by these names: *performance* (beat C, Rust,
Go and Zig under the count gate), *safety* (races and lifetime errors
rejected statically; checked failure), *zero cost when unused*, *explicit
capabilities and allocators* (nothing ambient), *one failure rule* (every
fallible operation is a `try` on its own line; no stored failure), and
*four backends* (interpreter, native, Clang Wasm, Direct Wasm, including
Wasm engines without threads).

## 1. Summary

| # | Lesson | Verdict | Proposed edit (section 4) |
| --- | --- | --- | --- |
| E1 | Share-nothing process heaps; messages copied | adapt: keep static lending, name the one shared heap | P1 |
| E2 | A process heap is the unit of reclamation and of failure | adapt: `arena_reset` is the recovery for a lent arena | P2 |
| E3a | `rest_for_one` restarts only later children | adopt as prior art for "cancel higher spawn indexes" | P3 |
| E3b | "Let it crash" with supervisor restart | reject in the language; the embedder is the supervisor for traps | P4 |
| E3c | Supervisors see every child exit | adapt: say which errors a scope drops | P5 |
| E3d | Untrappable `kill` | reject; state the hang it leaves and how to find it | P6 |
| E3e | Maximum restart intensity | adapt: any retry helper takes an explicit bound | P4 |
| E4 | One unbounded mailbox; selective receive | reject mailboxes; constrain the later channel slice | P7 |
| E5 | Preemption by reduction count | reject; state the fairness rule of strategy C | P8 |
| E6 | Hot code loading | reject, out of scope | P9 |
| E7 | Behaviours: patterns in the library, not the language | adopt | none |
| G1a | Growable, relocatable goroutine stacks | reject; supports the state-machine choice | P10 |
| G1b | M:N scheduler with per-processor queues | adapt: single queue first, with a measured trigger | P11 |
| G2 | Channels and `select` | adapt for `core:sync`: ends are owners, no random choice | P7 |
| G3a | `context.Context` is passed explicitly | adopt (already there); add the missing "never" token | P12 |
| G3b | Cancellation cause; deadline is a distinct error | adopt | P13 |
| G3c | Cleanup must not be cancelled | adopt: cleanup uses the underived capability | P14 |
| G3d | `ctx.Value`, forgotten `cancel`, `context.Background()` anywhere | reject; already impossible by construction | none |
| G4a | `errgroup`: first error in time wins | reject; spawn-order selection is kept | none |
| G4b | `errgroup.SetLimit`: bounded fan-out | adapt: decide what a full queue does | P15 |
| G5 | Race detector | adapt: dynamic checking as a test oracle for the static rules | P16 |
| G6 | Go's preemption history (1.2, 1.14) | reject preemption; adopt the lesson about tight loops | P8 |
| G7 | Goroutine leaks | adopt the structure (already there); a leak becomes a hang | P6 |
| G8 | Runtime always linked (about 2 MB on Wasm) | reject; evidence for section 6 of the design | none |

## 2. Erlang/OTP

### E1. Process isolation and share-nothing heaps

What Erlang does. "Each Erlang process has its own stack and heap which are
allocated in the same memory block and grow towards each other" [E3]. "All
data in messages sent between Erlang processes is copied, except for refc
binaries and literals on the same Erlang node" [E4]. Binaries larger than
64 bytes live in a reference-counted binary heap outside the process [E3].

What it buys: a process cannot corrupt another, a process can be killed at
any instruction, and each heap is collected alone. What it costs: a copy
and an allocation for every message, and atomic reference counts on the one
kind of data that is shared.

Crank. The design gets the same non-interference at compile time: a `mut`
place is lent to exactly one task and the parent root is locked until the
closing brace (design 2.4). No copy, no reference count, no runtime check.
Erlang's one exception to copying, large immutable binaries, is the same
shape as the design's read-only view row: immutable data is shared, and the
root is frozen for the scope.

Verdict: **adapt.** Keep static lending; copying on every hand-off fails
*performance*, and a per-task heap fails *explicit allocators*. What Erlang
shows is that the design has exactly one place where tasks share mutable
memory with no lend: the process or instance default allocator (design 3,
"stays usable from tasks"). Under strategy B that is the only lock a task
takes without asking for it. Edit P1 names it and gives it a measurement.

### E2. Per-process collection and arenas

What Erlang does. Collection is "a per process generational semi-space
copying collector" [E3]. A new process uses 327 words, 233 of them heap
[E4] (2616 bytes with 8-byte words; the multiplication is mine). When a
process ends its whole heap is released without tracing it **(unverified)**.

Lesson: the unit of failure and the unit of reclamation are the same
object. Nothing has to be repaired after a crash because the damaged memory
is discarded whole.

Crank. An arena lent `mut` to one task is already that region. The design
stops half-way: section 2.5 says a place lent `mut` to a failed scope must
not be read before it is reassigned (proposed E308), but does not say what
"reassign" means for an `Arena`, which cannot be assigned. Erlang's answer
maps directly: discard the region. `arena_reset(mut arena)` exists
([docs/reference/arenas.md](../reference/arenas.md)) and is that operation.

Verdict: **adapt.** Edit P2. The 327-word and 2048-byte ([G3]) figures are
the comparison baseline for "bytes per suspended task" in slice C7.

### E3. Links, monitors and supervision

What Erlang does. "Links are bidirectional" and a terminating process
"will send exit signals to all processes and ports that it is linked to";
the receiver terminates when it "is not trapping exits, and the exit reason
is something other than the atom `normal`" [E1]. With `trap_exit` "the exit
signal is converted to a message signal and added to the end of the message
queue of the receiver" [E1]. "Monitors are unidirectional" and deliver a
`'DOWN'` message [E1]. A supervisor restarts children by strategy:
`one_for_one`, `one_for_all`, and `rest_for_one`, where "the child
processes after the terminated process in start order are terminated" [E2].
Children "are started in the order specified by this list, and are
terminated in the reverse order" [E2]. Restart intensity and period
"default to `1` and `5`, respectively" [E2].

**E3a. Start order carries meaning. Adopt.** `rest_for_one` is the same
rule as the design's `fail_fast`: a failure affects only children started
later (design 2.3). OTP's reason is dependency (later children may depend
on earlier ones); Crank's is a schedule-independent scope result. Both hold
at once, and the design should cite the precedent and state the dependency
reading, because it tells users how to order spawns. Edit P3. OTP also
terminates in reverse start order; Crank has no terminate, but the design
does not say in which order unjoined tasks are joined at the closing brace
or in which order moved arguments of never-started tasks are dropped. Both
are observable through `defer` output. Edit P3 fixes them.

**E3b. "Let it crash" and restart. Reject in the language.** Restart works
in Erlang because (1) the crashed process's heap is discarded whole (E2),
(2) the supervisor shares no memory with the worker, and (3) a process can
be killed at any point. Crank has none of the three inside one instance:
tasks hold `mut` lends of the parent's memory, and a trap abandons the
instance without unwinding (design 4.2, allocation domains). Converting
traps into task errors would need unwinding or per-task heaps, which costs
programs that never trap; that fails *zero cost when unused* and
*performance*. What maps cleanly:

- A **checked error** is recoverable where it is written: `catch` on the
  `task_scope` expression, then try again. A restart is a loop in user
  code, with every attempt at a visible `try`. No supervisor process and no
  restart specification are needed.
- A **trap** is recovered one level up, by the embedder that instantiates
  the program. The instance is Crank's "process" in Erlang's sense: its
  memory is discarded whole and a fresh one starts from a known state. The
  design should say this in one sentence so nobody looks for an in-language
  restart. Edit P4.
- **Intensity (E3e).** OTP bounds restarts (1 in 5 seconds by default)
  because an unbounded restart loop turns one fault into a busy loop. Any
  later `core:` retry helper must take the attempt bound as an argument and
  a clock capability if it waits. Edit P4.

**E3c. A supervisor sees every exit. Adapt.** Under either policy the
design reports one selected error and drops the rest (design 2.3, rule 2).
Yet E307 is justified by "they would have to discard the errors of unjoined
tasks silently" (design 2.2). Both cannot be the principle. The honest
statement is: errors of tasks that are not joined explicitly are dropped
except the selected one, and a caller that needs every error joins every
handle. Edit P5 states this and rewords the E307 reason to the real one
(the scope result would have nowhere to go).

**E3d. `kill`. Reject.** An exit signal with reason `kill` cannot be
trapped [E1]. It is safe in Erlang only because of isolation. In Crank a
killed task would leave `mut`-lent places half-written and skip defers, so
"cancellation is a request, never a kill" (design 4.2) stays. The price is
the one Erlang avoids: a task that never reaches a cancellation point makes
its scope wait forever. See G7 and edit P6.

**Monitors.** `task.join` is the monitor: the parent observes a task's
result as a value and is not affected unless it writes `try`. `trap_exit`
turning a signal into a message is the same move as cancellation surfacing
as an ordinary `E!T` at a `try`. Nothing to change.

### E4. Mailboxes and selective receive

What Erlang does. Each process has one message queue. A `receive` selects
"the first message from the start of the message queue that matches" and
"all other messages in the message queue remain unchanged" [E5]. The
efficiency guide: "the entire message queue must be searched until it finds
a matching message. This is very expensive for processes with long message
queues" [E4]. The queue has no bound **(unverified)**; the receiver's
`message_queue_data` flag decides whether senders allocate on the
receiver's heap or in heap fragments [E3].

Verdict: **reject mailboxes.** An unbounded queue allocates on behalf of
the receiver with no allocator argument and no `try`, which fails *explicit
allocators*, the one `--memory-limit`, and *one failure rule*. Selective
receive is a linear scan hidden behind a keyword.

The useful half is selective receive's purpose: wait for one specific
reply. The design already has it with no queue: `task.join(move handle)`
waits for that task and no other.

Constraint on the deferred channel slice (`core:sync`, design 10), which
the design should record now. Under strategy A a task runs to completion at
its `spawn` (design 5.1). A producer that sends into a bounded channel
therefore fills it before any consumer exists. So either channels are
unavailable under the sequential executor, or a send that can never be
received is a checked error at `try channel.send`. D4's deadlock trap
(R020) is the wrong shape under the one failure rule: a trap abandons the
instance for a condition the program can handle. Also: capacity and the
arena that holds the buffer are explicit arguments. Edit P7.

### E5. Preemption by reduction count

What Erlang does. The emulator swaps a process out after 4000 reductions
(`#define CONTEXT_REDS 4000 /* Swap process out after this number */`
[E7]). A reduction is roughly one function call, and because Erlang loops
are function calls every loop is covered **(unverified)**.
`erlang:yield/0` "tries to give other processes ... a chance to execute"
with "no guarantee" [E8].

What it buys: no process can starve another, with no cooperation. What it
costs: a counter update and test on the call path of all code.

Verdict: **reject.** A counter on every call or loop back-edge is paid by
programs that start no task; it fails *zero cost when unused* and would
show up directly in the count gate. Crank loops are not calls, so
call-entry counting would not even cover them (Go learned this, G6). Under
strategy B the operating system already preempts threads. What is left:

- Strategy C runs a task until it suspends. One task that computes without
  suspending starves every other task on that thread. The design does not
  say so. Edit P8 states the rule (run to suspension, no time slice) and
  the remedy (compute goes to a strategy B executor).
- Cancellation latency equals the distance between cancellation points.
  The design says checks are explicit (4.1) but gives no guidance or
  measurement. Edit P8 adds both.
- The interpreter already has a reduction counter, the shared `steps`
  budget (design 5.1). It is the right place for a deterministic backstop
  and for seeded schedule exploration; it costs the compiled backends
  nothing.

### E6. Hot code loading

What Erlang does. "The code of a module can exist in two variants in a
system: current and old." "Fully qualified function calls always refer to
current code", and loading a third version terminates processes still in
the oldest one [E6].

Verdict: **reject; out of scope**, for four reasons. (1) It needs late
binding on cross-module calls, where Crank emits direct calls and
specialised generics; an indirect call there is weighted 4 by the count
gate on Wasm. (2) It needs long-lived processes that outlive a code
version; a structured task ends with its block, so there is nothing to
upgrade in place. (3) State must survive a layout change, which needs a
tagged, self-describing heap; Crank records have fixed layouts and no
runtime type information. (4) It breaks the "byte-identical artifact"
checks that section 6 of the design relies on. The equivalent service is
the embedder's: instantiate the new module and hand over state through the
host ABI. Edit P9 adds one line to the non-goals.

### E7. Behaviours

OTP divides "the code for a process in a generic part (a behaviour module)
and a specific part" [E9]. The language has spawn, send, receive and link;
servers, pools and supervisors are libraries.

Verdict: **adopt**; the design already does this (`base:task` holds the
primitives, `core:thread` the pool, and "channels as a language feature"
is a non-goal). One consequence to check before C3: a library helper such
as a parallel map must spawn a function it receives as a generic parameter.
The design allows a "spawned generic function ... checked after
specialisation" (2.4) but E301 allows only "a direct call to a named
function". Whether a call through a generic function parameter counts as
direct after specialisation is not stated. Edit P5 asks for that sentence.

## 3. Go

### G1. Goroutines, growable stacks and the M:N scheduler

What Go does. A goroutine stack starts at 2048 bytes (`stackMin = 2048`
[G3]; reduced from 8192 in Go 1.4 [G6]). "When a stack limit is reached, a
new, larger stack is allocated, all active frames for the goroutine are
copied there, and any pointers into the stack are updated" [G6]; growth is
"multiplicative, for constant amortized cost" [G3]. The scheduler
multiplexes goroutines (G) on worker threads (M) through processors (P),
with per-P run queues [G2]. Every function prologue checks the stack bound
**(unverified)**; idle Ps steal work from other Ps **(unverified)**; a
thread blocked in a system call hands its P to another thread
**(unverified)**; Go 1.0 had one scheduler lock and one global queue, and
per-P queues were introduced in Go 1.1 because of contention
**(unverified; design document at https://go.dev/s/go11sched)**.

**G1a. Growable stacks. Reject.** Relocating a stack requires the runtime
to find and rewrite every pointer into it. Crank's native backend emits C:
clang owns the frame layout, and a `mut` borrow of a local is a raw
address. The Wasm value stack cannot be read or moved at all. A prologue
check is also a per-call cost for every program (*zero cost when unused*).
This confirms the design's choice in 5.3 (state machines over stacks) and
gives it one more argument: a state-machine frame has an exact size known
at compile time, so "bytes per suspended task" can be below Go's 2048-byte
floor. Two gaps this exposes, edit P10:

- A **recursive** function with the `suspends` effect has no finite frame.
  The design must say what happens (reject, or one frame record per
  activation from the executor's arena).
- Frames "live in the arena passed to the suspending executor" (design
  5.3). Then calling a suspending function can fail for lack of arena
  space. Under the one failure rule that failure needs a `try` on the line
  of the call. Suspending primitives are fallible already, so the `try` is
  normally there, but the rule has to be stated: a function with the
  `suspends` effect is error-valued.

**G1b. Scheduler shape. Adapt.** The design's strategy B is a fixed pool
with one mutex-protected run queue (5.2). That is the design Go started
with and later replaced. For Crank the single queue is the right first
step (tasks are coarse, and "scope exit helps run queued tasks" already
removes the nested-scope deadlock), and work stealing "in the language
runtime" is correctly a non-goal: the executor is a library value, so a
stealing pool can be a second `core:thread` constructor with no language
change. What is missing is the measurement that says when. Edit P11 adds a
many-small-tasks benchmark to C4. Also from Go: a fixed pool has no
hand-off, so a task blocked in a system call occupies a worker. With
`worker_count` blocking tasks, no compute task runs. Edit P11 states it.

### G2. Channels and select

What Go does. An unbuffered channel communicates "only when both a sender
and receiver are ready"; channels "act as first-in-first-out queues"; "a
`nil` channel is never ready for communication" [G1]. `select` with
several ready cases picks one by uniform pseudo-random selection; sending
on a closed channel panics; a `go` statement does not wait and discards
the function's results **(all three unverified: the fetched copy of the
spec was truncated before those sections)**.

Verdict: **adapt, for the later `core:sync` slice only.** Phase 4 keeps
channels out (design 1), and E4 explains why they cannot work under
strategy A without a rule. When the slice comes:

- Take the bounded FIFO with explicit capacity and arena.
- Make the two ends distinct **owners** (D4's SPSC shape). Dropping the
  sender closes the channel; "send on closed" is then a use-after-move,
  rejected statically, where Go has a runtime panic. `nil` channels do not
  exist.
- Do not take random `select`. It makes results schedule-dependent by
  design, which breaks the parity argument of design 5 (A is a legal
  schedule of B and C, so schedule-independent programs agree). If a
  multi-way wait is needed, it chooses in source order among ready cases
  and is documented as schedule-dependent, like `print` from tasks.
- The same holds for a "first task to finish" join. Edit P7 adds it to the
  non-goals.

### G3. context.Context

What Go does. "Do not store Contexts inside a struct type; instead, pass a
Context explicitly to each function that needs it" [G7]. "Failing to call
the CancelFunc leaks the child and its children until the parent is
canceled", and `go vet` checks it [G7] [G8]. `WithCancelCause`,
`AfterFunc` and `WithoutCancel` were added later [G7] (Go 1.20 and 1.21,
**versions unverified**). Values are "only for request-scoped data" [G7].

**G3a. Explicit token. Adopt (already there), and close one gap.** Go's
rule is a convention with a linter; Crank's `task.Cancel` parameter is the
same rule enforced by the absence of any ambient token. Three Go pitfalls
are impossible by construction and need no edit (G3d): a forgotten
`cancel()` (the flag belongs to the scope and ends with it),
`ctx.Value` as an untyped ambient bag (no task-local storage, design 1),
and a function inventing a root context to escape its caller's
cancellation. The last one has a cost, though: the design gives no way to
call a function that takes `task.Cancel` from code that has no scope (the
`checksum` example of design 2.2 cannot be called from `main` directly).
Go's answer is `context.Background()`. Crank needs the same value with a
name that says what it is. Edit P12.

The pitfall that remains is "forgotten ctx" in its second form: a function
accepts the token and never checks it, or checks it outside its long loop.
Go has no tool for this. Crank can have one because cancellation points are
explicit calls. Edit P6.

**G3b. Cause. Adopt.** Go added `WithCancelCause` because "context
canceled" did not say why, and it has always had a separate
`DeadlineExceeded` error **(unverified)**. The design has one reserved
message, `task cancelled`, for four different events: a sibling failed,
the body failed, `task.request_cancel`, and a deadline
(`time.cancel_after`, design 4.1). For the first two the real error wins
by selection rules 1 and 2. For a deadline the scope result is
`task cancelled` (rule 3), and the caller cannot tell a timeout from a
request. Edit P13.

**G3c. Cleanup under cancellation. Adopt.** `WithoutCancel` exists because
cleanup that itself calls a cancellable operation fails immediately once
the context is cancelled. Crank has the same trap: a `defer` that flushes
through `fs.cancellable(files, cancel)` runs after the flag is set and
fails at once. The derived-capability design (open question 2) already
contains the answer: cleanup uses the original capability, not the derived
one. It should be written down as the rule. Edit P14.

**Waking a blocked task.** `AfterFunc` exists to run code when
cancellation happens, typically to unblock something. The design's scope
record is "one flag byte" (5.1). Under strategy B that byte must be atomic,
and a flag alone cannot wake a thread blocked in `read`. C5 promises "a
task blocked in a read observes cancellation within a stated bound" without
naming the mechanism. Edit P14.

### G4. errgroup

What Go does. `errgroup` "provides synchronization, error propagation, and
Context cancellation for groups of goroutines". "A zero Group ... does not
cancel on error." With `WithContext`, "the derived Context is canceled the
first time a function passed to Go returns a non-nil error". `Wait`
"blocks until all function calls from the Go method have returned, then
returns the first non-nil error". `SetLimit` bounds active goroutines and
`Go` then blocks; `TryGo` reports whether it started [G9].

The mapping is exact: zero `Group` is `join_all`, `WithContext` is
`fail_fast`, `Wait` is the closing brace.

**G4a. Which error. Reject Go's rule.** "First" in `errgroup` is first in
time, so two failing goroutines give a schedule-dependent result. The
design's lowest-spawn-index rule is better for *four backends* parity and
stays. `errgroup` is also opt-in; `go` remains available. Crank has no
unstructured spawn, which is the point.

**G4b. Bounded fan-out. Adapt.** A loop that spawns a million tasks under
strategy B allocates a million task records from the pool arena before any
of them finishes, then fails at some `try spawn` with `allocation failed`
(design 2.2, 3). `SetLimit` shows the alternative: back-pressure. Crank
has a cheaper form than blocking, because strategy A is a legal schedule:
when the queue is at its limit, `spawn` runs the task on the caller, at
the spawn, exactly as the sequential executor does. That needs no record
and cannot fail. This does not reopen open question 1 (`spawn` stays
`E!Task(T)` and is written `try spawn`); it changes how often the failure
can occur, and it is an owner decision. Edit P15.

### G5. The race detector

What Go does. Built with `-race`, it "only finds races that happen at
runtime, so it can't find races in code paths that are not executed", and
"memory usage may increase by 5-10x and execution time by 2-20x" [G10].

Verdict: **adapt.** As the language's answer to races it is rejected:
detection is dynamic, partial and expensive, and Crank rejects races
statically at no run-time cost (*safety*, *performance*). As a **test
oracle** it is adopted, because a static rule is only as good as its
implementation and its exemptions. The places where Crank's argument is
not carried by the checker: `extern "C"` (E305), the hand-written runtime
(allocator lock, atomic counters, arena slot table, design 5.2), and the
backends' own lowering. C4 already requires "ThreadSanitizer clean". Two
additions, edit P16:

- ThreadSanitizer sees native code only. Clang Wasm shares the emitted C,
  so it inherits that evidence; Direct Wasm has its own allocator and its
  own atomics and inherits none of it. The design should say what stands
  in for it. (That no race detector exists for Wasm engines is
  **unverified**.)
- The interpreter is the oracle and knows every lend. It can check the
  static rule dynamically: every write records the task that made it and
  fails if the place is not owned by, or lent `mut` to, that task. This is
  the race detector's idea at interpreter cost only, and it tests
  `crank_lang/semantics/origins.py` instead of trusting it.

### G6. Go's preemption history

Go 1.2: "a goroutine that was looping forever could starve out other
goroutines on the same thread ... The scheduler is invoked occasionally
upon entry to a function", so only loops containing a non-inlined call
could be preempted [G5]. Go 1.14: "Goroutines are now asynchronously
preemptible. As a result, loops without function calls no longer
potentially deadlock the scheduler or significantly delay garbage
collection", "supported on all platforms except `windows/arm`,
`darwin/arm`, `js/wasm`, and `plan9/*`", with the consequence that
programs "will see more slow system calls fail with `EINTR`" [G4].

Three lessons. (1) Preemption at function entry misses exactly the loops
that matter; it took Go from 1.2 to 1.14 to close that. (2) The fix was
signals, which Wasm does not have: `js/wasm` is in the exception list. Any
preemption scheme Crank adopted would fail *four backends*. (3) Go's
pressure came from the garbage collector needing every goroutine to stop.
Crank has no collector and no stop-the-world, so the strongest reason is
absent.

Verdict: **reject preemption** (same edit as E5, P8). The remaining risk,
a tight loop that never reaches a cancellation point, is handled by a
diagnostic (P6), not by a scheduler.

### G7. Goroutine leaks

"Goroutines are not garbage collected; they must exit on their own", and a
blocked sender is "a resource leak" [G11]. Go 1.26 adds an experimental
`goroutineleak` profile for goroutines "blocked on some concurrency
primitive ... that cannot possibly become unblocked", planned as default
in 1.27 [G12].

Verdict: **adopt the structure, which the design has**: a task cannot
outlive its block (goal 1), so a leak cannot exist and no detector is
needed. But the failure does not vanish; it changes form. A goroutine that
would leak in Go is, in Crank, a task that never ends, and the scope waits
for it (design 4.2, "Task ignores cancellation"). A leak is silent and
grows; a hang is loud and has one location. That is the better trade, and
the design should own it by saying how a hang is diagnosed. Edit P6.

### G8. A runtime that is always there

A Go WebAssembly binary has "the smallest possible size being around
~2MB" [G13], and `js/wasm` lacks asynchronous preemption [G4]. That
`js/wasm` runs all goroutines on one thread is **unverified**.

Verdict: **reject**; this is the cost that section 6 of the design exists
to avoid. No edit: the comparison table's "runtime scheduler and GC always
present" row already says it, and [G13] can be cited there.

## 4. Proposed edits to docs/design/concurrency-design.md

None of these is applied. Each names the section it changes.

| # | Section | Edit |
| --- | --- | --- |
| P1 | 3, "process/instance default allocator" bullet; 8, C4 exit | State that under strategy B the default allocator is the only mutable memory tasks share without a lend, and recommend one lent arena per task for allocation-heavy tasks. Add to C4's exit a `par-alloc` benchmark (each task allocates in the default domain) reported next to the same program with per-task arenas, so the cost of the shared lock is a number. |
| P2 | 2.5 | Define "reassign" per type. For a `mut Arena` lend the reassignment is `arena_reset(mut arena)` (or the arena's destruction); for a `Buffer` it is a clear or overwrite; for a scalar or record place an assignment. State that values allocated in a lent arena by a failed task are unreachable after the reset by the existing provenance rules. |
| P3 | 2.3; 7 | Cite OTP `rest_for_one` [E2] as prior art for "cancel only higher spawn indexes", and add the dependency reading: spawn a task after the tasks it logically depends on. Fix two unspecified orders: unjoined tasks are joined at the closing brace in spawn order; moved arguments of never-started tasks are dropped in spawn order (or reverse; pick one and test it with `defer` output on four backends). Add an Erlang column or paragraph to section 7. |
| P4 | 4.2, "Task traps" row; 1, non-goals | Add: recovery from a trap is the embedder's job (discard the instance, instantiate again); there is no in-language supervisor or restart, and a retry of a checked failure is a loop around `try task_scope`/`catch`. Add to non-goals: supervision trees and automatic restart. Note for phase 3: any `core:` retry helper takes an explicit attempt bound and, if it waits, a clock capability. |
| P5 | 2.2 (E307 reason); 2.3; 2.4 (E301) | Say outright that errors of tasks not joined explicitly are dropped except the selected one, under both policies, and that joining every handle is how to see all of them. Reword the E307 reason to "the scope result would have nowhere to go". State whether a call through a generic function parameter is a "direct call to a named function" after specialisation (needed for library helpers such as a parallel map). |
| P6 | 4.2, "Task ignores cancellation" row; 8, C2 | Add a row: a task that never reaches a cancellation point, or blocks in a non-cancellable operation, makes its scope wait forever; this is the form a Go goroutine leak takes here. Add a compile-time warning, computed in the function-effects framework: a spawned function that takes a `task.Cancel` parameter and contains a loop with no cancellation point reachable in its body. Add to C2's exit: the warning has accept and reject fixtures, and the interpreter's `steps` budget reports the spawn line of the task that exhausted it. |
| P7 | 1, non-goals; 10, last row; 9, new question | Add "first-to-finish join and `select`" to the non-goals, with the reason (schedule-dependent by design; breaks the parity argument of section 5). Record the constraints on `core:sync`: channel ends are distinct owners (drop of the sender closes; no send-after-close, no `nil` channel); capacity and arena are explicit; a send that cannot complete under the current executor is a checked error at `try`, replacing D4's deadlock trap R020; and either channels require a non-sequential executor or strategy A gets a stated rule. New open question: which of the two. Recommended: checked error, so the same source runs under A. |
| P8 | 5.3; 4.1; 5.2 "Interpreter"; 8, C2 | 5.3: state the fairness rule of strategy C: a task runs until it suspends; there is no time slice; compute-heavy work belongs on a strategy B executor. 4.1: add guidance that `core:` loops over unbounded input check the token once per chunk, not per element, and state the reason preemption is rejected (cost on every call or back-edge; no signals on Wasm, [G4]). 5.2: extend the interpreter's seeded permutation to choose among ready tasks at every suspension point under C. C2 exit: report executed instructions between consecutive cancellation points for the `tasks-fanout` benchmark, so latency has a number. |
| P9 | 1, non-goals | Add "hot code loading" with the one-line reason: it needs late-bound calls and long-lived processes; module replacement is the embedder's operation on instances. |
| P10 | 5.3; 8, C7 | Specify recursive functions with the `suspends` effect (recommended: rejected with a diagnostic in C7; lifted later with an explicit per-activation frame from the executor arena). State that a function with the `suspends` effect is error-valued, because acquiring its frame can fail, and that this failure is `allocation failed` at the `try` of the call. Add to C7's exit the baselines for "bytes per suspended task": Go 2048 bytes [G3], Erlang 327 words [E4]. |
| P11 | 5.2 "Native"; 8, C4 | State that a pool worker blocked in a system call is not replaced, so `worker_count` blocking tasks stop compute tasks; sizing is the caller's decision until C5/C7. Add to C4's exit a `tasks-fanout` run under the pool with small tasks, reporting summed instructions per spawn; a per-worker queue or stealing executor is justified only if that number shows queue contention, and it lands as another `core:thread` constructor, not a language change. |
| P12 | 4.1 | Add a token that is never cancelled, for calling cancellable functions from code with no scope: `task.never_cancelled() -> task.Cancel`. It reads a constant flag, needs no scope, and is easy to search for. State that it is the only way to obtain a token other than `task.cancel_token(scope)`. |
| P13 | 4.1; 4.2; 2.3 | Give deadline expiry its own reserved error, `deadline exceeded`, with `task.is_deadline(error)`; a scope cancelled by `time.cancel_after` selects it under rule 3 in place of `task cancelled`. Keep `task cancelled` for explicit requests and inherited cancellation. If typed errors land first these are two variants (open question 4). |
| P14 | 4.1; 5.1; 5.2; 8, C5 | 4.1: rule for cleanup: a `defer` or error path that must complete uses the original capability, never the one derived with `fs.cancellable`; add a fixture where a cancelled task flushes in a `defer`. 5.1/5.2: the scope flag is one plain byte under strategy A and an atomic under B. C5: name the wake mechanism for a blocked task (a per-scope wake descriptor polled together with the file descriptor, or equivalent) and make "stated bound" a number. |
| P15 | 2.2; 3; 9, new question | New open question: what `spawn` does when the executor's queue is at its limit. Options: fail with `allocation failed` (current text), or run the task on the caller as strategy A does. Recommended: caller-runs with an explicit `max_queued` argument to `thread.pool`; it bounds memory, cannot deadlock, preserves the scope result, and leaves `try spawn` in place for the record allocation that remains. Measure both on a million-task fan-out before deciding. |
| P16 | 5.4; 8, C3 and C6 | 5.4: add a dynamic lend check in the interpreter (every write records its task; a write to a place not owned by or lent `mut` to that task is an internal error), run on all task fixtures as a test of the spawn classification. C3 exit: that check is on. C6: state what replaces ThreadSanitizer for Direct Wasm (recommended: the C4 fixtures over 200 runs under a threads-capable engine, plus a stress fixture for the allocator lock). |

## 5. Review notes on the design, independent of Erlang and Go

Found while reading; each is covered by an edit above.

1. Design 2.2 justifies E307 by not discarding errors silently, while 2.3
   discards all but one (P5).
2. Design 2.5 uses "reassigning" for places that include arenas, which
   cannot be assigned (P2).
3. No token exists outside a scope, so the document's own `checksum`
   example can only be called from inside a `task_scope` (P12).
4. A deadline and an explicit cancel give the same scope result (P13).
5. Frames in an arena make calls to suspending functions fallible; the
   one failure rule needs that stated (P10).
6. Join order at the closing brace and drop order of never-started tasks'
   arguments are observable and unspecified (P3).
7. "One flag byte" is not sufficient under strategy B or for C5 (P14).

## 6. Sources

Fetched 2026-12-10. Quotations in this document are from these pages as
served that day.

Erlang/OTP:

- [E1] Erlang Reference Manual, Processes: https://www.erlang.org/doc/system/ref_man_processes.html
- [E2] OTP Design Principles, Supervisor Behaviour: https://www.erlang.org/doc/system/sup_princ.html
- [E3] ERTS, Erlang Garbage Collector: https://www.erlang.org/doc/apps/erts/garbagecollection.html
- [E4] Efficiency Guide, Processes: https://www.erlang.org/doc/system/eff_guide_processes.html
- [E5] Erlang Reference Manual, Expressions (receive): https://www.erlang.org/doc/system/expressions.html
- [E6] Erlang Reference Manual, Compilation and Code Loading: https://www.erlang.org/doc/system/code_loading.html
- [E7] OTP source, `erts/emulator/beam/erl_vm.h` (master): https://github.com/erlang/otp/blob/master/erts/emulator/beam/erl_vm.h
- [E8] ERTS, `erlang` module (`yield/0`, `bump_reductions/1`): https://www.erlang.org/doc/apps/erts/erlang.html
- [E9] OTP Design Principles, Overview: https://www.erlang.org/doc/system/design_principles.html

Go:

- [G1] The Go Programming Language Specification (Channel types only; see the note in G2): https://go.dev/ref/spec
- [G2] Go source, `src/runtime/proc.go` header comment (master): https://github.com/golang/go/blob/master/src/runtime/proc.go
- [G3] Go source, `src/runtime/stack.go` (master): https://github.com/golang/go/blob/master/src/runtime/stack.go
- [G4] Go 1.14 Release Notes, Runtime: https://go.dev/doc/go1.14
- [G5] Go 1.2 Release Notes, Pre-emption in the scheduler: https://go.dev/doc/go1.2
- [G6] Go 1.4 Release Notes, Changes to the runtime: https://go.dev/doc/go1.4
- [G7] Package `context`: https://pkg.go.dev/context
- [G8] Analyzer `lostcancel`: https://pkg.go.dev/golang.org/x/tools/go/analysis/passes/lostcancel
- [G9] Package `errgroup`: https://pkg.go.dev/golang.org/x/sync/errgroup
- [G10] Data Race Detector: https://go.dev/doc/articles/race_detector
- [G11] Go Blog, "Go Concurrency Patterns: Pipelines and cancellation": https://go.dev/blog/pipelines
- [G12] Go 1.26 Release Notes, Runtime: https://go.dev/doc/go1.26
- [G13] Go Wiki, WebAssembly: https://go.dev/wiki/WebAssembly

Not verified, listed so they can be checked: reductions counted per
function call; a process heap freed without tracing at exit; the mailbox
having no bound; Go's prologue stack check, work stealing, system-call
hand-off and the Go 1.0 to 1.1 scheduler change
(https://go.dev/s/go11sched); the spec wording for `go` statements,
`select` choice and send on a closed channel; the Go versions that added
`WithCancelCause`, `AfterFunc` and `WithoutCancel`;
`context.DeadlineExceeded`; single-threaded `js/wasm`; the absence of a
race detector for Wasm engines.
