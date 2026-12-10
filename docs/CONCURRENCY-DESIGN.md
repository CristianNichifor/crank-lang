# Concurrency design

Status: design only, nothing implemented. Phase 4 of [ROADMAP.md](../ROADMAP.md)
("Structured tasks with cancellation on all four backends"). Entry depends on
phase 2 host capabilities. Diagnostic codes below use the concurrency range (E250-E269, R020-R029) of
the registry in docs/DESIGN-ORDER.md (branch `docs/design-order`); the
highest code in use today is E212.

## Summary of decisions

Threads first with no `async`/`await`; structured `scope` blocks only, no
detached spawn; data-race freedom from the existing borrow rules plus a fixed
type table (no `Send`/`Sync` traits, no lifetime annotations); a `Spawn`
capability that selects an inline or thread-pool executor; arenas are
thread-affine; results are schedule-independent for fork-join and SPSC
channels; a trap in any task traps the program.

## What exists today (read for this design)

- No closures or function values: the `SPEC.md` grammar has only named `fn`
  calls. A task is therefore a named call; there is no capture analysis to add.
- Borrowing: `origins.py` `check_read`, `check_write` and `call` reject overlapping
  argument roots when one is exclusive; `leave_scope` and `check_defers` end
  loans. `frontend.py` `Checker.call`, `Checker.root` and `Checker.read_roots`
  compute the roots. `ownership.py` `Ownership.expr`/`block`/`join` track moves.
- Capabilities: `using C` passes a hidden context pointer; one declared context
  per function; `IO` is an empty built-in context (SPEC "Errors, capabilities,
  and allocation"; `examples/direct-capabilities.uni`).
- Arenas: `Arena` cannot be transferred, returned or contained; `Allocator` is
  a mutable-formal-only authority (SPEC "Allocation domains", "Borrowed
  allocator authority"; `arena_provenance.py` `ArenaProvenance`,
  `RegionLoanVerifier`). Eight arena slots per instance.
- Traps do not unwind (`docs/ALLOCATION-DOMAINS-DESIGN.md`); native
  `uni_trap` in `c_runtime.h` flushes stdout and calls `__builtin_trap`.
- Process-global runtime state that is not thread-safe: `uni_identity_counter`
  and the live-allocation count in `c_runtime.h`; the Wasm free-list allocator
  (`direct_wasm_memory.py`, `wasm_allocator.py`).
- Effects: `function_effects.py` fails closed on node kinds outside
  `_KNOWN_NODES`; flags are listed in `_FLAGS`.
- Lowering: `ir.py` `Lowerer.specialize` generates concrete functions per
  comptime mapping; `Lowerer.node` lowers statements.
- Build: `backend.py` `_build_artifacts` builds native with `-std=c11` and Wasm
  with `--target=wasm32 -ffreestanding -nostdlib`; `direct_wasm.py` `build` has
  `profile="hosted"`; `wasm_binary.py` `OP` has no atomic opcodes and one
  unshared memory. `frontend.py` `native_only_feature_token` and
  `reject_foreign_features` already reject a feature per target at build time.
- Hosts: `wasm-worker.mjs` already runs a module inside a Worker;
  `runtime.py` `Interpreter.execute_statement`/`call` share one `steps` budget.

## Async or threads

| Language | Model | Lesson for Crank |
| --- | --- | --- |
| Rust | `thread::scope` plus `async` state machines; `Send`/`Sync` auto traits | Scoped threads give safe borrowing across threads with no runtime. `async` splits the ecosystem and needs pinning. |
| Go | Goroutines on growable stacks, GC, channels | Cheap tasks, but unstructured, data races are possible, and it needs a runtime and GC. |
| Zig | `async` removed in 0.11; returning as an `Io` interface passed as a value | The executor is a parameter, so one function body works blocking or evented. Language-level async was too costly to keep. |
| Swift | `async let`, task groups, `Sendable`, cooperative cancellation | Structured scopes and cancellation tokens are the right shape; colouring and actors are not needed here. |
| C++ | `std::jthread`, `stop_token`, C++20 atomics | Source of the memory-ordering names and the stop-token pattern. |

**Recommendation: threads first.** Reasons:

- Crank has no closures or function values, so an `async` transform would be a
  new state-machine lowering in `ir.py`, the interpreter and both Wasm
  backends, with borrow rules across suspension points. That is the largest
  possible change for the least measured need.
- A blocking call with an executor capability is the Zig `Io` result: the
  source is not coloured, and the executor behind `Spawn` can change later
  (stack switching on Wasm, an event loop) without changing programs.
- Self-hosting the compiler is CPU-bound fork-join, which threads serve.

Deferred, recorded: phase 5 Component Model async interfaces may need
suspension at export boundaries. That is decided in phase 5, with evidence,
using the Wasm stack-switching proposal or an export-only transform.

## Syntax

```ebnf
statement  += "scope" block ;
expression += "spawn" call | "join" "(" "move" identifier ")" ;
```

New keywords: `scope`, `spawn`. New built-in types: `Task(T)`, `Sender(T)`,
`Receiver(T)`, `Atomic(T)`, context `Spawn`.

```
fn sum(xs: []u64) -> u64 {
    mut total: u64 = 0
    for x in xs { total += x }
    return total
}

fn parallel_sum(xs: []u64) -> u64 using Spawn {
    let mid = xs.len / 2
    scope {
        let left = spawn sum(xs[0..mid])        // shared read loan of xs
        let right = spawn sum(xs[mid..xs.len])  // a second shared read loan
        return join(move left) + join(move right)
    }
}

fn fill(part: mut []u8, seed: u8) -> !void { ... }

fn parallel_fill(data: mut []u8) -> !void using Spawn {
    try scope {
        for mut part in chunks_mut(mut data, 4096) {  // disjoint by construction
            spawn fill(mut part, 7)                   // unjoined: joined at scope exit
        }
    }
}

fn main() -> !void {
    with Spawn = try spawn_pool(4) {     // or spawn_inline(): no threads
        ...
    }
}
```

- `spawn f(args)` has type `Task(R)` where `R` is the return type of `f`.
  `Task` is an owner: it moves, it cannot leave its scope, and `join(move t)`
  consumes it and yields `R`.
- A `Task` not joined explicitly is joined at scope exit in spawn order. If any
  spawned function returns `!T`, the `scope` statement is error-valued and
  needs `try` or `catch`, by the existing "ignoring an error is rejected" rule.
- `return`, `break` and `try` may leave a scope; the join happens first, with
  the same structured-exit cleanup that `defer` uses.

Channels and atomics:

```
fn produce(out: Sender(u32), n: u32) -> !void {
    mut i: u32 = 0
    while i < n { try send(mut out, i); i += 1 }
    return                               // dropping the Sender closes the channel
}
fn consume(in: Receiver(u32)) -> u64 {
    mut total: u64 = 0
    while true {
        let item = recv(mut in) catch { break }   // error when closed and empty
        total += item as u64
    }
    return total
}
fn pipeline(n: u32) -> !u64 using Spawn {
    try scope {
        let (tx, rx) = try channel(u32, 64)       // bounded, allocates once
        spawn produce(move tx, n)
        let total = spawn consume(move rx)
        return join(move total)
    }
}
```

- `channel(T, capacity)` returns `!(Sender(T), Receiver(T))`. Both ends are
  owners. Neither is copyable, so a channel is single-producer,
  single-consumer. `sender_clone` (multi-producer) is a later slice and is
  marked non-deterministic.
- `send` blocks when full and fails when the receiver is gone; `recv` blocks
  when empty and fails when closed and empty. A channel carries only owned
  values with no borrowed or arena provenance: `T` follows the reserved-buffer
  element rules, views are excluded by type, and a sent owner must have
  default-domain provenance in `arena_provenance.py` (E260).
- `Atomic(T)` for `T` in `bool`, `i32`, `u32`, `i64`, `u64`, `usize`:
  `atomic(T, initial)`, `atomic_load`, `atomic_store`, `atomic_swap`,
  `atomic_add`, `atomic_sub`, `atomic_and`, `atomic_or`,
  `atomic_compare_exchange(a, expected, new, success, failure)`. The ordering
  argument is required and is one of `.relaxed`, `.acquire`, `.release`,
  `.acq_rel`, `.seq_cst`. There is no default. Atomic arithmetic wraps, as in
  C11; this is the one arithmetic that does not trap, and it is documented as
  such.

## Checking rules

A spawn is checked as a call (`Checker.call`), with three changes.

1. **Loans last to the end of the scope.** `origins.py` records each spawned
   call's borrowed and exclusive roots on the scope instead of releasing them
   after the call. Every later statement in the scope, including other spawns,
   is checked against them with the existing `check_read`/`check_write`. Two
   tasks may read one root; a `mut` loan excludes every other use, the parent
   included, until the scope ends.
2. **Disjoint mutable parts** come only from `chunks_mut(mut xs, n)` iteration
   in the first slices. Each iteration binding is a distinct root. Proving two
   explicit ranges disjoint with `affine.py` `proves` is a later slice.
3. **Type table instead of traits.** Decided per type, recursively:

| Kind | Moved into a task | Lent shared | Lent `mut` |
| --- | --- | --- | --- |
| Copyable values | copy | yes | one task |
| Owners (`Buffer`, `ByteBuf`, owning records/enums) | yes | via slice | one task |
| `[]T` views (any provenance) | n/a | yes | one task |
| `Sender`, `Receiver` | yes | no | one task |
| `Atomic(T)`, `[]Atomic(T)` | no | yes (always a shared borrow) | n/a |
| `Arena`, `Allocator`, owners with arena provenance | no | no | no |
| `Task(T)` | no | no | no |
| Context without `mut` fields, `Spawn` | n/a | yes | n/a |
| Context with `mut` fields, `IO` | n/a | no | no |

The conservatism is deliberate: a spawned function may not declare `using` a
context with `mut` fields or `using IO`. Output therefore stays on the parent
and its order is the same on every backend. A locked or channel-backed output
capability is phase 2 work.

**Borrowing from the enclosing scope, without lifetime annotations.** Evaluated
and accepted: a task may borrow read-only (or one task `mut`) from the
enclosing function, as in Rust `thread::scope`, with no copy and no
reference count. The origin system can prove it because `scope` is lexical
and joins before it exits: every root lent to a task is declared outside the
scope block or is a scope-level binding, and `origins.py` holds the loan until
`leave_scope` for that block, which the join precedes. No lifetime syntax is
added; the callee is a named function, so its existing parameter borrow
summary is all the checker needs. A spawned function's result must be owned
with no borrowed or arena provenance (E260), so nothing borrowed flows back
through `join`.

**Arenas are thread-affine.** An `Arena`, an `Allocator` authority and any
owner carved from an arena stay on the task that created them: they cannot
be moved into, lent to, returned from or sent to another task. Moving a whole
arena together with its owners is **not** allowed: `Arena` is already
non-transferable, provenance is tracked per local root, and a sound move would
have to transfer every dependent owner and the instance slot at once. That can
be revisited with evidence. A task that needs an arena creates it inside the
task. Read-only and `mut` slices of arena-backed storage may still be lent,
because a slice carries no allocator authority and cannot grow, free or reset;
the loan blocks `arena_reset` and arena destruction in the parent (E253).

Other rules:

- `scope` requires the enclosing function to declare `using Spawn`. Today a
  function has one declared context; phase 2 must allow a set
  (`using IO, Spawn`). That is a prerequisite, not part of this design.
- `comptime` generics: `spawn` of a generic function is checked after
  specialisation in `Lowerer.specialize`, like any call. `Task(T)`,
  `Sender(T)`, `Receiver(T)` and `Atomic(T)` elaborate to concrete types as
  generic data does. The type table is applied to the concrete type.
- `unsafe` and foreign calls: a foreign function is not assumed thread-safe.
  A spawned function that can reach one (`may_foreign` in
  `function_effects.py`) is rejected in the first slices.
- `function_effects.py` gains `may_spawn` and `may_block` flags; `scope`,
  `spawn` and `join` join `_KNOWN_NODES` so nothing fails closed by accident.

Proposed diagnostics:

| Code | Message |
| --- | --- |
| E250 | `spawn` outside a `scope` block |
| E251 | `scope` requires `using Spawn` |
| E252 | `Task` cannot leave its scope (returned, stored or moved out) |
| E253 | value is borrowed by a task until the scope ends |
| E254 | type cannot be moved into or lent to a task (names the table row) |
| E255 | spawned function uses a context or foreign call that cannot be shared |
| E256 | atomic operation needs an explicit ordering |
| E257 | invalid ordering (`.release` on load, `.acquire` on store, failure stronger than success) |
| E258 | `Atomic` cannot be copied, moved, returned or passed `mut` |
| E260 | value with borrowed or arena provenance cannot cross a task boundary |
| E259 | feature needs the Wasm threads profile (build-time, per target) |
| R020 | deadlock: every task in the program is blocked (trap) |

## Semantics shared by all backends

**Determinacy.** Tasks share no mutable state except through `mut` loans (one
task each), SPSC channels and atomics. A program that uses only scopes, joins
and SPSC channels is a Kahn process network: its results, its errors and
whether it traps are the same under every schedule. The interpreter's
schedule is therefore a valid reference for the other three backends. Stated
limits:

- Atomics and the later multi-producer channels admit several outcomes.
  Differential tests for them must compute schedule-independent results (a
  counter total, a sorted merge).
- A program with one task that traps and another that never terminates traps
  on a thread pool and may hang on the inline executor. Only terminating
  programs are compared.

**Errors.** `join` returns the task's `R`, including `!T`. At scope exit the
scope's value is the error of the failing unjoined task with the lowest spawn
index, not the first to fail in time.

**Cancellation.** Cooperative, in the style of Swift and C++ `stop_token`. Each
scope has a token. `try check_cancel()` (needs `using Spawn`) fails with the
built-in cancellation error when the token is set; blocked `send`/`recv` wake
and fail the same way. When a task fails, the scope cancels only tasks with a
**higher spawn index**, and a cancelled scope cancels its child scopes. With
that rule the lowest-index failing task is never cancelled by a sibling, so
the scope's reported error is the same under every schedule. A cancellation
error is never the reported error when another task failed.

Open decision, recommended conservative answer: after a scope fails, data lent
`mut` to a cancelled task holds valid but schedule-dependent values. The
checker should treat those places as unreadable on the error path until
reassigned (a new diagnostic in the cancellation slice). Timeouts need a clock
capability and are phase 2 work; they are inherently non-deterministic.

**Traps.** A trap in any task ends the whole program, as today. No unwinding,
no poisoning, no survivor. Native: `uni_trap` aborts the process. Wasm: the
host terminates every worker and reports one trap. Interpreter: the `Fault`
stops the scheduler. Deadlock is a trap (R020), as Go reports it.

**Allocation.** Nothing in `scope`/`spawn`/`join` allocates: a task's frame
(arguments, result slot, state word) lives in the parent's stack frame, which
the scope guarantees outlives the task. `channel` and `spawn_pool` allocate
once, visibly, and return `!`. The default domain becomes thread-safe only in
programs that spawn on a thread pool. Arenas need no lock because they are
thread-affine: a task creates its own arena and allocates from it freely. The
eight-slot arena limit is per instance and must become per program with a
locked slot table.

## Lowering

IR (`ir.py`, `ir_verify.py`, `immutable_ir.py`): new nodes `scope`, `spawn`,
`join`. For each spawned callee signature the lowerer synthesises a frame
record and a thunk `fn thunk(frame: mut Frame)`, the same way `specialize`
generates functions. `liveness.py` treats scope exit as a use of every lent
root and every `Task`.

| Backend | Inline executor | Thread pool |
| --- | --- | --- |
| Interpreter (`runtime.py`) | Run the task to completion at `spawn`; `join` reads the stored result. | Same schedule. With channels, tasks run on Python threads under one baton that switches only at blocking operations, so runs are reproducible. One shared `steps` budget. |
| Native C (`backend.py`, new `c_task_runtime.h`) | Direct call of the thunk. | pthread pool created by `spawn_pool`; one locked queue; the parent runs pending tasks of its own scope while it waits, so nested scopes cannot starve the pool. Channels are a ring buffer with futex or condvar wait. Atomics are C11 `stdatomic.h` with the written ordering. `-pthread` is added only when the program spawns. |
| Clang Wasm (`backend.py`) | Direct call. No imports added, so the freestanding zero-import rule holds. | `-matomics -mbulk-memory`, shared imported memory with a fixed maximum, export `uni_task_entry(frame)`. Each worker instantiates the same module on the shared memory; globals (stack pointer, context) are per instance, which gives thread-local state for free. |
| Direct Wasm (`direct_wasm.py`, `wasm_binary.py`) | Direct call. | Shared-memory limits flag and the `0xFE` atomic opcodes added to `OP`; allocator lock in `direct_wasm_memory.py`; same host contract as Clang Wasm. |

Host contract (`HOST-ABI.md`, `wasm-runtime.mjs`, `wasm-worker.mjs`): one import
`env.task_spawn(frame: i32) -> i32`; blocking uses `memory.atomic.wait32` and
`memory.atomic.notify`. Under Node and browsers the program already runs in a
Worker, which is where blocking is allowed. Under Wasmtime the same import is
provided by the runner (wasi-threads shape).

Wasm atomics are sequentially consistent only. Both Wasm backends and the
interpreter strengthen every ordering to `.seq_cst`, which is a valid
refinement of the weaker orderings.

**Single-threaded fallback.** `spawn_inline()` is available on every target and
profile. On a Wasm build without the threads profile `spawn_pool(n)` fails with
an ordinary error, so a program can fall back with `catch`. Programs that use
channels or blocking atomics need a second runnable task, which the inline
executor cannot provide without stack switching; they are rejected at build
time for that target (E259), following `reject_foreign_features`. So a program
either means the same thing on a target or does not build for it.

## Interactions

- **Capabilities:** `Spawn` is the only way to create a task. A library without
  `using Spawn` is provably sequential, visible in its signature and in
  `may_spawn`. The hidden context pointer is copied into each task frame.
- **Arenas:** thread-affine, see Checking rules.
- **Runtime counters:** `identity_token` and `live_allocations` become atomic
  in the threaded runtime variant only.

## Principles check

1. **Safety by default.** Can safe code reach undefined behaviour? No. A data
   race needs two tasks reaching one place with one writing; scope-long loans
   forbid it, and arenas and allocator authorities never leave their task. Tasks cannot outlive borrowed data because the scope joins first.
   Stated conservatism: no `IO`, mutable contexts or foreign calls in tasks,
   disjoint mutation only through `chunks_mut`, SPSC channels only, no
   detached tasks.
2. **Proven checks cost nothing.** No check is removed. The join at scope exit
   and the channel bounds are kept. Nothing new goes in the proof list.
3. **One meaning, every backend.** Identical for the determinate subset (see
   Determinacy), to be shown by differential tests that run each program on
   the interpreter, native, Clang Wasm and Direct Wasm with both executors.
   Recorded departures: atomics and multi-producer channels admit several
   outcomes; weak orderings are strengthened on Wasm; channel programs do not
   build for single-threaded Wasm.
4. **Performance.** Baselines: C with pthreads, Rust `thread::scope`, Go
   goroutines with `sync.WaitGroup`, Zig `std.Thread`. Primary evidence is the
   deterministic instruction count of the inline executor against the
   hand-written sequential program (target: within the 1% gate), and summed
   per-thread instruction counts for the pool. Wall-time scaling is secondary.
   Expected gap: Go and Rust with work stealing will beat a single locked
   queue on many tiny tasks; that is to be reported, with task granularity as
   the cause. Nothing is measured yet.
5. **Explicit over implicit.** `scope`, `spawn`, `join`, `move`, `mut`, the
   ordering argument and `using Spawn` are all in the source. The only
   allocations are `channel` and `spawn_pool`, both `!`-valued.
6. **Zero cost when unused.** A program with no `scope` emits byte-identical C
   and Wasm: the task runtime header, `-pthread`, shared memory and the
   allocator lock are emitted only behind a feature token. Gate: emitted
   artifacts unchanged and `bench_changed.py` at 0 for every existing program.
7. **Established standards.** C11/C++20 memory model and ordering names
   (without `consume`); POSIX threads; the WebAssembly threads proposal
   (shared memory, atomics, wait/notify). Departure recorded: Wasm thread
   creation is not standardised, so it is a host import.
8. **Measure and record.** The async decision, the queue design and the
   cancellation rule are recorded here; each slice records its counts in
   ROADMAP.md, including negative results (for example if the locked queue
   needs replacing).

## Benchmark that gates it

`benchmarks/programs/par-checksum`: checksum a fixed generated buffer in N
chunks with `chunks_mut` and `scope`, then fold the per-chunk results in spawn
order. Variants: sequential, inline executor, pool of 4. Ports in C
(pthreads), Rust (`thread::scope`), Go and Zig in `benchmark_programs.py`.

- Gate 1: inline executor within +1% executed instructions of the sequential
  variant on native, Clang Wasm and Direct Wasm
  (`bench_changed.py --max-count-increase 1`, `wasm_instruction_profile.py`).
- Gate 2: pool-of-4 total instructions across threads within +1% of inline
  plus a fixed per-task budget, counted with `perf_event_open` and inherit.
- Gate 3: all existing programs unchanged (0 instructions).
- Secondary: wall time against the four ports; `chan-pipeline` (the SPSC
  example above) gates channel cost per item once channels land.

## Test plan

- `tests/reject/`: one fixture per diagnostic E250 to E260, plus each "no" cell
  of the type table, a `mut` root lent to two tasks, parent use of a lent root,
  `arena_reset` under a loan, and a `Task` escaping.
- `tests/pass/` and conformance (`conformance.py`): fork-join, nested scopes,
  early `return`/`break`/`try` out of a scope, error selection by spawn
  index, cancellation, owner moved through a channel, per-task arenas,
  generic spawned functions.
- Differential (`fuzz_differential.py`, `wasm-differential.mjs`): every pass
  program on four backends with inline and pool executors; pool runs repeated
  with varied worker counts and injected yields; trap programs compare the
  trap outcome.
- Native pool builds run under ThreadSanitizer in CI.
- `test_backend_emission.py`: emitted C and Wasm for existing programs are
  byte-identical. `test_cli_function_effects.py`: `may_spawn`, `may_block`.
- Leak checks: `live_allocations() == 0` after scopes on every path.

## Implementation plan

Each slice lands on all four backends with its differential tests.

| # | Slice | Rough size |
| --- | --- | --- |
| 0 | Prerequisite (phase 2): several contexts per function | separate design |
| 1 | Parser and checker for `scope`/`spawn`/`join`, `Task(T)`, `Spawn` context, E250 to E255; scope-long loans in `origins.py`; effects flags | ~600 lines + tests |
| 2 | IR nodes, frame and thunk synthesis, liveness; inline executor on interpreter, native, Clang Wasm, Direct Wasm; `par-checksum` gates 1 and 3 | ~700 lines |
| 3 | `chunks_mut` iteration with distinct roots | ~250 lines |
| 4 | Native thread pool runtime, thread-safe counters, feature token; TSan job; gate 2 | ~500 lines C + 200 |
| 5 | Errors across joins and cooperative cancellation, with the error-path readability rule | ~400 lines |
| 6 | Wasm threads profile: shared memory, atomic opcodes, allocator lock, host `task_spawn`, Node and Wasmtime runners, E259 | ~800 lines |
| 7 | `Atomic(T)` with orderings, E256 to E258 | ~400 lines |
| 8 | SPSC channels, deadlock trap, baton scheduler in the interpreter; `chan-pipeline` | ~700 lines |
| 9 | Later, each with its own evidence: affine disjoint ranges, `sender_clone`, work stealing, a shareable output capability | open |

Slices 1 to 3 deliver deterministic fork-join everywhere with no runtime.
Slices 4 to 6 meet the phase 4 exit. Slices 7 and 8 are additive.

## Risks

The multi-context prerequisite is undesigned. Tuple destructuring of
`channel`'s result and the `.relaxed` ordering literals are new surface syntax.
Wasm thread creation is outside the standard and differs per runtime. A single
locked queue may not reach Go or Rust on fine-grained tasks. The cancellation
readability rule needs a soundness argument in SPEC.md before slice 5.