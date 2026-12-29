# Threads, Wasm threads and I/O inside tasks (design)

Status: partly built.

- Built: T1, T2, T3a, W3 and S2; literal writes and mixed groups of T3b; cancellable reads and
  [deadlines](#file-read-deadlines) of T4; Node workers of W1; and suspension on native socket
  grants as a part of S1. Sections 1.1, 2.6 and 3.1 and the parts of 3.2 describe it, with [Wasm
  workers](../reference/wasm-workers.md) and [channels](../reference/sync.md).
- Not built: the rest of T3b, threads under Wasmtime (W1), a browser host (W2), blocking sockets
  that a guest opens freely (N1) and general suspension (S1).

This note covers the thread and task I/O work in phase B of the [roadmap](../../ROADMAP.md).

It extends [Concurrency](concurrency-design.md) (strategies A, B and C, slices C1 to C8),
[Shared atomic cells](shared-atomics-design.md), [Parts of one slice](parallel-parts-design.md)
and section 4 of [Core depth](core-depth-design.md), which parked Wasm threads. Where this
note and section 4 of core depth differ, this note replaces it: Wasm threads get a plan
and a build order now, built behind the native slices.

Evidence labels: **cited** is a file in this tree; **proposal** is this note's decision;
**unverified** is the state of outside standards and engines from memory, to be checked
at the entry of the slice that depends on it. No benchmark was run for this note.

The language rules apply throughout: words over sigils, qualified calls
(`task.join`, `fs.read`), explicit allocators and capabilities, and no backward
compatibility: an old form is deleted when its replacement lands.

## 1. Threads beyond `task.parallel`

### 1.1 What exists today (cited)

- **Structured tasks** (SPEC.md "Structured tasks (slice C1)"). `try task_scope tasks =
  task.scope(executor, policy) { ... }`, `try spawn tasks, f(args)`,
  `task.join(move handle)`. A scope joins every task at its closing brace; `return`,
  `break` and `continue` cannot leave it (E307). `crank_lang/frontend/task_forms.py`
  rewrites the forms before checking, so no backend has a task node.
- **Executors.** `task.sequential()` runs each task at its spawn. `task.parallel(host)`
  borrows the `Host`, uses the permission `threads`, and in a native build with
  `--threads N` runs consecutive spawns on up to N threads; in every other build it is
  `task.sequential()`. The pool in `runtime/c/c_runtime.h` (`uni_pool_worker`) runs on
  pthreads, and on Windows on a slim reader-writer lock, condition variables and
  `CreateThread` (slice T1; `tests/test_windows_thread_pool.py`).
- **Which tasks run beside others by default.** Only a task whose every effect the compiler knows
  and no other task can see: computation and storage from the system heap or a lent
  allocator. A task that may print, use the host, open an arena of its own, call a
  function only the running program knows, or fail under `fail_fast` runs on the
  caller at its spawn. So the parallel result is the sequential result by construction.
  `crank effects FILE` lists each spawn with the reason.
- **What may cross a spawn** (SPEC.md "What tasks may share",
  `crank_lang/semantics/task_loans.py`): copies, `move` of an owner, `ref` lends
  (frozen for everyone, E172 on change), `mut` lends (exclusive), host tokens with a
  position (exclusive even by `ref`), `DirectoryAccess` and `AnywhereAccess`
  (`pub(package) trait Shareable` in `core/host.crk`), and `ref atomic.AtomicCell(T)`
  (shared, each access atomic). C pointers, `CFn`, `with` context values and views
  of temporaries are E304; a task that can reach an `extern "C"` function is E305.
- **Cancellation and deadlines** (SPEC.md "Cancellation tokens (slice C2)", "Clocks and
  deadlines"): `task.Cancel` tokens, `try task.check(cancel)`, `task.Policy.fail_fast`
  and `join_all`, `time.cancel_after(scope, clock, span)`. The default checks a deadline
  at a spawn or a `task.check`. The [file read deadlines](#file-read-deadlines)
  option also checks during a wait for pipe input.
- **`base:atomic`** (`base/atomic.crk`): `AtomicCell(T)` with load, store, swap,
  compare-exchange and add; natively `__atomic_*` builtins, on Wasm the plain body
  because no Wasm memory is shared.
- **Limits.** Native builds can opt in to [parallel file I/O](#parallel-file-io),
  [read groups](#t3a-guarded-read-pairs) or [literal writes](#guarded-writes).
  The number of tasks at a scope is fixed in the source
  (`spawn` in a loop is E309). See [channels](../reference/sync.md) and
  [Wasm workers](../reference/wasm-workers.md) for supported operations.

### 1.2 Proposed thread model (proposal)

**T-1. Every thread belongs to a task scope.** The language gets no `thread.start`, no
detached thread and no thread handle. A thread is something an executor uses to run tasks
of a scope, and every scope joins its tasks before its closing brace. A long-lived worker,
such as the accept loop of a server, is a task of a scope in `main` that lives as long as
`main`. Reason: a detached thread outlives the loans the checker reasons about, and the
data-race argument of section 1.3 needs every loan to end at a join.

**T-2. The executor is the only way to threads, and it is a capability.** `task.parallel(host)`
stays the one executor that uses threads; a library that takes `executor: task.Executor`
can use threads only if its caller handed it a parallel one. The build flag
`--threads N` stays the upper bound for the program, because it is a deployment fact
(cores of the target, memory per stack), not a property of the source. Question 1 asks
whether the program may also lower it.

**T-3. A task may run beside others when its effects go only through what it holds alone.**
By default a host effect keeps a task on the caller. Under this proposal a task runs beside others
when every effect it has goes through a capability that was moved to it or lent `mut` to
it, or through a `Shareable` capability whose operations do not depend on order.
Opening a path under a `DirectoryAccess` can still conflict with a rename. An exclusive
`mut host.FileAccess` protects the handle's position. Two handles can still refer to
one file, even through different paths.

The shared standard streams stay as today. A task that writes to
`host.stdout` through `print` runs on the caller. A task that wants to report text
builds it in a lent `mut` byte builder and the caller prints it after the join, in spawn
order. Outside observers (another process watching two files) may see the writes of two
tasks in any order in time; the final content of each file is the sequential one.

**T-4. Explicit allocators per thread.** There is still no thread-local or task-local
default allocator. A task allocates in what it is given: an arena lent `mut` to it alone,
or the system heap, which is thread-safe (cited: SPEC.md). Opening an arena inside a task
stops keeping the task on the caller once the arena slot table takes a lock on create and
destroy (concurrency-design 5.2); the arena itself is then owned by that task and needs no
lock. Pool bookkeeping stays on the caller's frame (built C4).

**T-5. What may cross threads, in words.** The rules of SPEC.md "What tasks may share"
already are the Send and Sync of other languages. They get names that read as words and
one public place, `base:task`:

| Property | Meaning | Who has it |
| --- | --- | --- |
| `task.Givable` | a value of the type may be moved or copied into a task | every type whose fields all are, except C pointers, `CFn`, `with` context values and views of temporaries |
| `task.Shareable` | several tasks may hold a `ref` to it at once and use every operation that takes `ref` | plain data under `ref` (read-only), `atomic.AtomicCell(T)`, `DirectoryAccess`, `AnywhereAccess`, constants |

Both are derived by the compiler from the fields; nobody writes `impl task.Givable`.
Only `unsafe` code in a `vendor:` or `core:` module may declare one for a record that
wraps a C pointer, with the reason in a comment (the unsafe-model rules apply). The
`pub(package) trait Shareable` of `core/host.crk` moves to `base:task` and the copy in
`core:host` is deleted. Diagnostics keep their numbers (E172, E304) and name the property
that is missing: "`Parser` is not task.Givable: field `source` is a C pointer".
Recommended name choice is question 2.

**T-6. Calling C from a task.** E305 stays until a declaration says the C function may run
on several threads. The interop design adds one word on the `extern "C"` declaration for
it (question 3). `unsafe` is not required, because the C side is already trusted for
memory safety by the import itself; the word is the author's promise about threads.

**T-7. Tasks in a loop and channels are separate designs.** `spawn` in a loop is
parallel-parts B; channels are the `core:sync` slice with the constraints already recorded
in concurrency-design section 10 (distinct owner ends, explicit capacity and arena, no
`select`, a blocked send or receive is a checked error under the sequential executor).
This note only fixes that both obey T-1 to T-5.

### 1.3 Why there are no data races (argument)

A data race is two accesses to one memory location from two threads, at least one a write,
not ordered by happens-before, and not both atomic. Every location a task can reach falls
in exactly one of these cases:

1. **Owned by the task.** It was moved in, or allocated by the task. The spawner gave up
   the owner at `move` (use after move is an error), so no other thread names it until
   the join hands the result back.
2. **Lent `ref`.** Every holder, the spawner included, may only read until the loan ends;
   a write or move is E172. Reads do not race with reads.
3. **Lent `mut`.** Exclusive: any use by another holder is E172. Disjoint places
   (`pair.left` and `pair.right`, constant indices, `views.split_mut`) are different
   locations, proved apart by the checker.
4. **An atomic cell.** Every operation of `base:atomic` is one atomic instruction, so
   concurrent accesses are atomic by definition. Weaker orderings than sequentially
   consistent need `unsafe` (E763).
5. **Allocator state.** An arena is reached by one task only (rule of SPEC.md "An arena
   has no lock"); the system heap and the runtime counters (`live_allocations`, identity
   tokens, arena slot table) are locked or atomic in builds that link the pool.
6. **Host state behind a token.** A token with a position is exclusive (case 3).
   Host calls through different tokens can still affect the same resource. Conflicting
   operations must run in spawn order even when the host serialises individual calls.
7. **Constants.** Never written.

Loans end only at a join that surely runs, and the pool completes a task with a release
store that the joiner reads with an acquire load, so every write of a task happens-before
every use after its join. Calls the source does not show (trait methods, closures,
generic functions, `Cleanup` bodies) are classified after specialisation, and a call
through a function value only the running program knows keeps the task on the caller.
What remains outside the argument is exactly what is marked: `unsafe` blocks and
C functions declared safe for threads (T-6). Two independent checks back the argument:
the interpreter's dynamic lend oracle on every task fixture (concurrency-design P16) and
ThreadSanitizer on every native threaded fixture (shared-atomics-design section 6).

## 2. Wasm threads

### 2.1 Outside state (unverified; check at slice W1 entry)

- The **threads proposal** gives shared linear memory (a `shared` flag on the memory
  limits), atomic loads, stores and read-modify-write instructions (the `0xFE` prefix),
  `memory.atomic.wait32`, `wait64` and `notify`, and `atomic.fence`. It is finished
  and shipped in every major engine. Wasm itself has no way to start a thread; the host
  instantiates the same module again on the same memory.
- **Browsers** (Chrome, Firefox, Safari) give shared memory only to pages that are
  cross-origin isolated (`Cross-Origin-Opener-Policy` and `Cross-Origin-Embedder-Policy`
  headers), and threads are Web Workers. The main thread of a page may not block in
  `memory.atomic.wait32`.
- **Node** has shared memory, `Atomics` and `worker_threads`; `node:wasi` has no
  wasi-threads.
- **Wasmtime 36.0.6** runs the [legacy guest](../../tools/checks/wasm_thread_probe/wasi.c)
  with `-W threads=y -S threads=y`. Wasmtime 51.0.0 rejects `-S threads=y`.
  Shared memory support alone does not provide the spawn import.
- **wasi-threads** (one import, `wasi.thread-spawn`, and an export
  `wasi_thread_start`) is legacy for WASI preview 1. Its successor is the
  shared-everything-threads proposal for the component model, still early. **WASI 0.2**
  has no threads.

### 2.2 Decision (proposal)

Build Wasm threads, after the native slices, in a shape that does not bet on an unstable
standard: the module asks its host to start a worker through one import, the same import
in two spellings.

- `--wasi` builds import `wasi.thread-spawn` and export `wasi_thread_start`, on
  hosts that provide the legacy interface.
- Builds for the plain host contract (HOST-ABI.md, `env` imports) import
  `env.start_worker(start, argument) -> i32`, which the JavaScript glue in
  HOST-ABI.md "JavaScript integration" implements with a Web Worker or a Node worker.
- When a stable WASI threads design ships, it becomes a third spelling and the legacy
  one is deleted (no backward compatibility).

This keeps decision D4-5 of concurrency-design (thread creation by host import) and
replaces question 1 of core-depth section 4 ("keep Wasm sequential until WASI threading
is stable"): sequential stays the default, threads become an opt-in build.

### 2.3 How each backend emits it (proposal)

A Wasm build has threads only with `--threads N`; without it the module is
byte-for-byte what it is today (no shared flag, no atomic opcodes, no new import).

**Clang Wasm.** Compile with `-matomics -mbulk-memory` and link with
`--shared-memory --import-memory --max-memory=` derived from `--memory-limit`. The
C runtime's pool (`runtime/c/c_runtime.h`) gets a Wasm branch: instead of
`pthread_create` it calls the start import; instead of a condition variable it waits
with `__builtin_wasm_memory_atomic_wait32` and wakes with `notify`. `base:atomic`
drops the `__wasm__` plain body in threaded builds and uses the `__atomic_*` builtins,
which Clang lowers to Wasm atomics (sequentially consistent only, a valid refinement).
Each worker instance gets its own shadow stack, carved from the pool's stack region by
the start entry, which sets the `__stack_pointer` global of that instance; globals are
per instance, so no TLS area is needed for it. The system allocator takes a lock (a
compare-exchange on a word, waiting with `wait32`). The no-reentry guard of HOST-ABI.md
becomes per instance.

**Direct Wasm.** The encoder writes the shared flag on an imported memory and the atomic
opcodes for `base:atomic` and the pool. The pool is the same algorithm as the C one,
written once in the shared IR runtime support so both Wasm backends agree.
`crank_lang/backends/direct_wasm/wasm_allocator.py` gets a lock around its free list, and
the start entry sets the per-instance stack pointer global. This is the largest item and
comes last (slice W3).

**Browser main thread.** A threaded module may wait, so its entry must not run on the
page's main thread. The JavaScript glue runs the module's entry in a worker and forwards
the result; calling a threaded export on the main thread fails with a host error naming
the rule, not a hang.

### 2.4 Fallback when the host has no threads (proposal)

The program never chooses between two code paths. `task.parallel(host)` already means
"up to N threads"; on a host without threads it means one.

- A non-threaded build (no `--threads`) runs every task on the caller, as today.
- A threaded build whose start import reports that it cannot start a worker (returns a
  negative number: no cross-origin isolation, `node:wasi`, a host without the option)
  runs that task on the caller. The pool already runs a task on the caller when its
  queue is full (concurrency-design question 8), so this is the same path, not a new
  one.
- A host that cannot instantiate shared memory at all refuses the module at load time
  with the engine's own error. The host contract says so; HOST-ABI.md gets a line that
  a threaded module needs a host with shared memory, and the non-threaded build of the
  same source is the fallback for such hosts.

Results are identical in every case because of T-3 and the built C4 rule: tasks that
run beside others have no effect another task can see, so the result does not depend on
how many threads ran them.

### 2.5 Deterministic tests on four backends (proposal)

- Every task fixture runs on the interpreter, native, Clang Wasm and Direct Wasm and
  compares result, output bytes and `live_allocations()`, as today.
- Threaded fixtures run twice on each compiled backend: without `--threads` and with
  `--threads 4`; both must print the same bytes. The Wasm threaded runs use Wasmtime
  with the threads options for `--wasi` and Node workers for the `env` host, both
  available on Linux, macOS and Windows runners.
- The interpreter runs threaded fixtures with a seeded permutation of ready tasks at
  each join point; the seed is printed on failure so the run can be repeated.
- A stress fixture for each Wasm allocator lock runs 200 times in the nightly lane, not
  in the pull-request lane, to keep CI time flat. ThreadSanitizer covers native only;
  for Wasm the 200-run stress and the interpreter oracle stand in for it.
- A test asserts that a module built without `--threads` has no shared flag, no atomic
  opcode and an unchanged import section, so the zero-cost claim is checked.

### 2.6 Node worker execution contract

`crank run-wasm-workers` is the explicit request for concurrent Wasm
execution. Clang Wasm and Direct Wasm use Node worker threads and shared
memory. The interpreter and ordinary Wasm builds execute these task
groups on the caller. Native builds can use their existing bounded pool.
An explicit Node worker run fails if the engine cannot create shared
memory, workers cannot start or no parallel group executes. It never
retries a failed invocation on the caller.

The caller owns submission, joins and result publication. Each group
gets a fresh ticket generation within the invocation. Workers persist
across successful joins. `work.submit` consumes the team and batch into
a caller-owned pending submission. Workers borrow its `Batch`.
`work.finish` consumes the submission and returns the team once the
workers' loans have ended at join. Cancelling a `core:work` batch closes
admission and preserves the exact claimed prefix. Tasks finish admitted
chunks before joining, and a later batch starts with a fresh claim
cursor. Joins both publish results and establish that the group has
stopped writing. A trap fails the invocation and tears down its workers
before the host reports failure.

The [scoped team fixture](../../tests/fixtures/work-team.crk) cancels and
drains the first batch and completes a second batch using the same team.
It checks each result against the exact claimed range. The worker CLI
tests observe both Node runners' worker IDs and exits. They check reuse across multiple groups,
normal shutdown, shutdown after a worker trap in a later group and
refusal when shared Wasm memory is unavailable.

## 3. File and network I/O inside tasks

### 3.1 Today (cited)

`core:host` tokens carry the authority: `Stream`, `FileAccess` (with a position),
`DirectoryAccess` and `AnywhereAccess` (no position, `Shareable`). `core:fs` and
`core:io` calls are blocking host calls (`fs.read(file: mut host.FileAccess, into: mut
[]u8) -> Error!usize`). A token with a position is exclusive in a task (E172 even by
`ref`). By default these calls run on the caller. The file options below
leave [network operations](../reference/net.md) on the caller.

### 3.2 Two ways to wait

**Blocking host calls on pool threads.** The opt-in file options below
use the native task pool. By default keep writes on the caller and
complete them before evaluating a later spawn argument or running an inline task
that could observe them. The [file ordering fixture](../../tests/fixtures/task-file-order.crk)
covers independent writes, appends through hard links and a size query in a spawn
argument. By default file calls still run on the caller as specified today.

A blocked worker occupies one of the bounded pool's threads until the
host call returns. Other threads can keep running.

#### Parallel file I/O

On hosted Linux, macOS or Windows, `--parallel-io` lets one group of 2 to 32
operations read, write or sync independent regular files. On Windows,
follow the [held file requirements](#windows-file-reads). The
[mixed example](../../tests/support/parallel-io.crk) appends to two files
while reading from two others. Inspect the spawns and build it with

```sh
./crank effects tests/support/parallel-io.crk
./crank build tests/support/parallel-io.crk --target native --threads 2 --parallel-io --build-facts -o outputs/parallel-io
```

**When to opt in.** The flag applies to every eligible scope in the
build. Keep each input's contents, size and read-relevant metadata stable.
Give writes and syncs exclusive access to their files. Reserve enough space
and quota for each operation to succeed or fail independently. Other
processes must tolerate reordered effects across files, including timestamps.
For example, leave the flag off if a full disk could change which write
succeeds or if a reader relies on one output appearing before another.
The runtime cannot verify these guarantees.

**Choosing a build.** Set `--threads N` to at least two. The thread count
bounds the pool, so 32 operations can share a smaller pool. A build with
no eligible group fails. The flag excludes `--memory-limit`, `--emit c`,
`--parallel-file-reads`, `--parallel-file-writes` and `--file-read-deadlines`.
Use the [read deadline options](#file-read-deadlines) for timed reads.
Existing permissions for `files` and `threads` still apply.

**Writing a group.** Use `task.scope(task.parallel(host), task.Policy.join_all)`.
Place adjacent spawns of the following functions or
[user-defined tasks](#user-defined-io-tasks) inside the scope, then
let the closing brace join them in spawn order.
You can repeat one operation or mix several. Use a distinct named mutable
file binding for each spawn.

| Call | Other arguments | Required file right |
| --- | --- | --- |
| `fs.read` | Named mutable byte destination | Read |
| `fs.read_at` | Named mutable byte destination and a literal or named `u64` offset | Read |
| `fs.write` | String literal or named `[]u8` slice with known backing storage | Write |
| `fs.sync` | None | Write |

The [compiler](../../crank_lang/semantics/task_io.py) checks all loans,
including backing storage. Two writes can share an input slice. A read
cannot change storage another task reads or writes. Independent I/O scopes
may occur in branches, match arms, by-value collection loops, checked
range loops and while loops. Each visit creates fresh frames. Intervening
statements, aliasing loop captures and pending outer waits can prevent
dispatch. Direct file-only groups require implicit joins and the parallel executor.
Groups with user file functions can join explicitly after the final spawn.
The [file and compute example](../../tests/fixtures/general-file-compute.crk)
joins a read before collecting a calculation started earlier. Only the file
frame contributes a handle to the identity and permission checks.
Ineligible scopes retain ordinary scheduling. A larger group is never
split to run a qualifying prefix.

**Dispatch and completion.** On each visit, the caller captures the
arguments once. It checks each required right before inspecting any
descriptor. The [identity check](../../runtime/c/c_task_file_identity.h)
on Linux and macOS requires distinct regular files by device and inode.
Windows checks volume and file IDs. Hard links, repeated
opens of one file, special files, uncertain identity, a missing right,
a disabled executor or failure to start any worker keep the whole group on the
caller in spawn order. Each call retains its ordinary rights checks.
To sync the file just written, place the sync after the write group joins.

Once dispatched, a call can block indefinitely. The caller retains every
loan and waits for all results before propagating the first error in
spawn order. A failed write may leave a prefix. A failed sync does not
undo a write. No operation is replayed. See the
[task report](../reference/function-effects.md#parallel-file-io) for
`io_candidate` and the `guarded_io` build facts.

#### File effects at a join

A join reports a result. It cannot rewind the file. The
[file pipeline](../../applications/file_pipeline/README.md#compare-two-files)
checks the left result before the right on every visit to its comparison
loop. It uses `join_all` with explicit joins, so a failed left fill can
coexist with a successful right fill. Only a successful pair advances the
comparison offset. With implicit joins, the first error in spawn order
wins. With explicit joins, the caller chooses which result to inspect first.

| Observation | Result and progress | Example or check |
| --- | --- | --- |
| Both fills succeed | Compare only the returned lengths. A short block at EOF can end the comparison. A short individual read may need another read. | [Fragmented inputs](../../tests/test_file_pipeline.py) |
| One fill fails partway through a block | Propagate the read error. The bytes already read and both cursor positions survive. The sibling finishes and both handles are released. | [Failure during the second block](../../tests/test_file_pipeline.py) |
| Both header reads reach EOF after a prefix | Under `join_all`, implicit joins propagate the left error. Explicitly joining the right first propagates its error instead. Both prefixes remain. Under `fail_fast`, the right task is cancelled before reading and its cursor stays at the start. | [Competing file errors and cancellation](../../tests/test_task_file_partial_order.py) |
| Cancellation requested before a spawn | The later task in that scope returns `Cancelled` at the join without entering its body. A separate call with a cancelled token checks the required right before checking that token. | [Cancelled read](../../applications/file_pipeline/checkpoint.crk) |
| Cancellation requested after a header read | The first join still returns its byte count. Resume from the payload. A token copied into an earlier task cannot observe a later cancellation request. | [Cursor and destination checks](../../tests/test_file_pipeline_admission.py) |
| Deadline reached at the spawn gate | Join reports `DeadlineExceeded`. No read starts and the destination is unchanged. | [Zero-duration test clock](../../applications/file_pipeline/checkpoint.crk) |
| Deadline passes between fragments or before comparison | The timed comparison keeps one budget across both inputs and counts only matching bytes from checked pairs. Already read bytes remain consumed. | [Timed comparison](../../applications/file_pipeline/README.md#compare-with-a-deadline) and [byte-clock tests](../../tests/test_file_pipeline.py) |
| Deadline races an admitted read | A completed read keeps its bytes and cursor movement. Another read can expire independently. An in-progress syscall can outlast the deadline. | [Native deadline groups](../../tests/test_task_file_deadline_groups.py) |
| Deadline passes during the last file write | Check the same token again before returning from the task. Abandon the temporary file on expiry, even if the host accepted every byte. A write failure wins over a later deadline or close error. | [Timed copy](../../applications/file_pipeline/README.md#copy-with-a-deadline) and [prefix and clock tests](../../tests/test_timed_copy.py) |
| Write fails after the host accepts a prefix | The prefix remains. Neither a later error nor cancellation rolls it back. Replaying a whole append could duplicate data. | [Partial write and cleanup](../../tests/test_task_file_writes.py) |

`--parallel-io` does not add preemption. The
[deadline-specific native path](#file-read-deadlines) and
[Node worker waits](../reference/wasm-workers.md#cancellable-file-and-stream-operations)
each require their own host support. The [checkpoint example](../../applications/file_pipeline/README.md#resume-after-cancellation)
uses only ordinary sequential task semantics. It makes no claim about
interrupting a blocked read, cancelling a running write or worker overlap.

#### User-defined I/O tasks

Use a normal function when an operation needs its own loop, protocol state
or cleanup. [Reading two files](../../tests/fixtures/general-file-io.crk)
shows cursor and positioned reads in one task. The
[socket example](../../tests/fixtures/general-io.crk) branches on a short
read, calls another function, retains a partial transfer and runs a defer.
Use `./crank effects tests/fixtures/general-io.crk` to inspect admission.

The [call graph check](../../crank_lang/semantics/task_io_functions.py)
follows helper calls and cleanup. Each task has one mutable resource
parameter anywhere in its signature. Other captures include byte slices,
named scalar values, references to plain inline data, clocks, deadlines,
cancellation signals and shared atomics. Borrow checks cover their backing
storage. The runtime validates every file right needed on any path before
dispatch. A branch that might write requires a write grant even if a
particular invocation only reads. A refused group retains the ordinary
per-operation permission checks.

Keep setup, grant claims, closure of the resource, allocation, foreign
calls and nested task scopes outside the scheduled body. Unknown targets
and unrelated host effects prevent admission. A legal call may still
run sequentially. Every protocol must tolerate that possibility or use
bounded waits. A function may use ordinary checked arithmetic and indexing.
The usual source-order error and debug-trap rules apply.

The [native scheduler](../../runtime/c/c_task_io_fibers.h) preserves the
call stack across network waits. It reserves up to 32 stacks of 8 MiB each
before dispatch. POSIX reserves an additional 64 MiB inaccessible guard
per stack. Windows uses OS fibers. These are virtual address reservations,
separate from Crank allocator accounting. Failure during preparation
releases prepared stacks and selects source order before any task starts.
No stack migrates between threads. The coordinator visits runnable frames
in spawn order and waits for combined interests in intervals of at most
10 ms. A wake rechecks the task's own socket, signal and original deadline.
Finite file and compute siblings use the existing bounded pool. If the pool
is unavailable the coordinator runs them too. A regular disk operation
or lengthy computation can delay a deadline check. There is no preemption
of arbitrary host calls.

The [rendezvous tests](../../tests/test_general_io.py) stall two peers
until a third makes progress, check deferred cleanup and cover timeout
and cancellation after a prefix. The [file tests](../../tests/test_general_file_io.py)
check simultaneous entry and refusal on repeated identities and missing
rights. [Worker execution](../reference/wasm-workers.md#independent-tcp-grants)
uses separate Wasm stacks for general network functions.

#### Mix a stream transfer with file or compute tasks

On hosted Linux, macOS and Windows, `--parallel-io` accepts direct
stream transfers in a `join_all` scope with 2 to 32 adjacent spawns.
The other spawns may be the file operations above or tasks that
ordinarily qualify for the pool and take only simple copied scalars
or shared references. The compiler checks the loans of the entire
group before selecting it. File spawns keep their rights and identity
checks.

Get `let executor = task.parallel(host)` before `net.take(move host)`.
Use that executor in `task.scope(executor, task.Policy.join_all)`.
Supported stream calls include `net.read`, `net.write`,
`net.read_exact` and `net.write_all`. For simultaneous send and
receive on the same connection, use `net.split` and spawn
`net.read_half` and `net.write_half` on their respective bindings.
The cancellable and interruptible half operations also qualify. Capture
a deadline token before entering the mixed scope or pass a shared signal
to an interruptible operation. Each half retains its transferred prefix
when the operation returns a cancellation or deadline error.
Use named mutable bindings for the connection or halves and destinations.
Pass a literal or a named byte slice for a write. The spawns must precede
the scope's joins. An explicit join can handle a network error where the
containing function uses a different error enum.

A native group can contain one whole-connection transfer or one transfer
per split direction. If all network calls are single reads or writes,
the runtime attempts each transfer without blocking. When a pipe would
block, the frame keeps its loans while other tasks run. The coordinator
polls the private pipe ends on POSIX. On Windows it sleeps for up to
10 ms before retrying the pipe probes. The caller can run these rounds
alone if pool startup fails. A short transfer completes its frame, so
retries never duplicate bytes. See the [duplex example](../../tests/support/parallel-duplex-steps.crk).

Groups with exact relay transfers or general network functions preserve
each suspended call stack. Even if pool startup fails, the coordinator
can run ready siblings. Every group retains its loans until all tasks
finish and publishes results in spawn order.
A disabled executor or failed file guard always selects source-order
execution on the caller. Protocols must allow that fallback or use bounded
waits.

Run the [mixed example](../../tests/support/parallel-mixed-io.crk)
through `crank-stream` with `--backend native --network --parallel-io
--threads 2` and a connection grant. Add `--scratch-files` for the
example's output file on Linux. See the
[launcher documentation](../../tools/connected_stream/README.md#file-tasks-on-a-tcp-stream).

#### Windows file reads

On hosted Windows with at least two threads, use `--parallel-file-reads`
with 2 to 8 direct `fs.read` or `fs.read_at` calls, or use
`--parallel-io` with 2 to 32 read, write and sync calls. This example
includes cursor and positioned reads.

```sh
./crank build tests/fixtures/task-file-read-parallel.crk --target native --threads 2 --parallel-io --build-facts -o outputs/read-windows
```

Open each file through `fs.open_path` and keep exclusive access to stable
synchronous local disk files in binary mode through the last join. Allow
access times to change in any order. The caller must guarantee these
conditions. The caller checks the rights required by each operation
before the [Windows guard](../../runtime/c/c_task_file_windows.h)
inspects held handles. Each handle must identify
a disk file with a nonzero volume serial number and a nonzero 128-bit file
ID. Directories, devices, reparse points, deletion pending, failed queries
or repeated identities keep the whole group on the caller. No guard opens
a path or moves a cursor. The same completion and error rules apply as
for [guarded read pairs](#t3a-guarded-read-pairs).

On Windows `fs.read_at` reopens the held object and reads through its own
Win32 handle with an independent cursor. It uses no additional CRT descriptor.
[Guarded writes](#guarded-writes) and [read deadlines](#file-read-deadlines)
use the same held-file identity checks when grouped.

#### Guarded writes

The [write fixture](../../tests/fixtures/task-file-write-group.crk) appends
to three files. To opt in on hosted Linux, macOS or Windows, use

```sh
./crank build tests/fixtures/task-file-write-group.crk --target native --threads 2 --parallel-file-writes --build-facts -o outputs/append
```

This flag is a promise about every qualifying group in the program.
Use exclusive, stable ordinary files. Reserve sufficient space, quota
and independent failure budgets. Do not rely on the order of filesystem
timestamps or external observations between the writes. A successful
identity check alone cannot establish these conditions. Leave the flag
off for shared budgets, special files, ordered output or externally
visible intermediate states.

The compiler selects a whole top-level parallel `join_all` scope only
when every argument is a simple mutable file binding or literal bytes.
This excludes computed arguments, observations between spawns, mixed
reads and writes, explicit joins, deadlines and cancellation. The
caller owns every frame and keeps all loans until completion. The
runtime checks all write rights before inspecting held descriptors.
Hard links, pipes and failed identity queries keep the entire group on
the caller. If no worker can start, execution also stays on the caller.
Each call keeps its normal partial-write and error behavior. The caller
joins in source order after all writes complete, even on failure. No
write is retried as a whole, rolled back or made durable by this option.
The [execution tests](../../tests/test_task_file_writes.py) exercise
actual overlap, late fallback, partial failure and descriptor cleanup.

#### T3a. Guarded read pairs

The same guard covers pairs and larger groups of up to eight reads.
[This four-read example](../../tests/fixtures/task-file-read-group.crk)
mixes cursor and positioned reads, then checks the next byte at each cursor.

**Activation.** Opt in per executable or library build on hosted Linux,
macOS or [Windows](#windows-file-reads). For example, from the repository root run

```sh
./crank build tests/fixtures/task-file-read-branches.crk --target native --threads 2 --parallel-file-reads --build-facts -o outputs/read-pairs
```

The option requires at least two threads and rejects other targets, a
memory limit or C-only emission. Without a file scheduling option,
`--threads` and `task.parallel(host)` leave file calls on the caller. The
`files` and `threads` permissions continue to apply. The private host
cancellation adapter stays disabled. Use stable files and allow reordered
access times, as described below.

**Static eligibility.** The rules here apply to the flag alone. For the
combined flags see [file read deadlines](#file-read-deadlines). Require an
entire checked `join_all` scope with two
to eight consecutive direct spawns of the resolved bundled
`fs.read` or `fs.read_at` declarations, followed by their original implicit joins
in source order. The executor must be the compiler-recognized explicit parallel
executor. Each read must have the trusted signature and typed result, simple named
mutable file and buffer arguments, and (for `read_at`) a literal or simple named
position. Require complete, disjoint loan roots for all spawns, including backing
storage for mutable views, and reject any position input that conflicts with the
loans of any other read. Reads can share an immutable position input. Confirm
those facts after checked-function reuse as well as fresh checking.
No intervening work, explicit joins, waits, other host effects, forwarding
calls, fail-fast policy, cancellation or deadlines qualify. Capture
only the validated arguments, without moving any potentially failing or observable
argument evaluation ahead of the first call. The fixed limit bounds the
frames and identity scratch storage on the caller's stack. Larger scopes stay
on the caller in full. No eligible prefix runs separately.

An eligible scope can occur in an ordinary conditional arm, a by-value
collection loop or an integer range loop without a `continue` latch. For
ranges, require the checked loop index, bound comparison and matching
increment. All reads finish before the increment and any deferred close
at the end of the iteration. Each visit captures fresh arguments and repeats
the guard on the current descriptors, even when an earlier open used the
same descriptor number. A join error exits before the next iteration. Mutable or borrowed
iteration, `while`, range-loop latches and enclosing task scopes remain
outside the supported subset. No spawn can add tasks to an outer scope from a loop.

**Runtime guard.** Check every held capability for read rights before
querying any file. Reject repeated or negative descriptors. On Linux and
macOS, at most one
`fstat` per descriptor must establish a regular file with a nonzero inode.
Compare each device and inode pair to every earlier one. This rejects
duplicates, separate opens and hard links to the same object even when the
first two reads would have passed alone. Replacing a name leaves the identity
of the held object unchanged. The guard opens no files and moves no cursors.

**Completion and observable behavior.** The caller owns the task handles,
stack frames, file capabilities and buffer storage throughout. Each invocation
borrows its inputs exclusively and is the sole writer of its own result.
The transitions below apply to the entire scope unless they name a single task.

| State | Next action and ownership |
| --- | --- |
| Eligible | Capture safe arguments once. Check the executor, rights and all held identities before submitting any task. |
| Refused | If a check fails or no worker can start, the caller executes every call once in spawn order. A statically ineligible scope uses ordinary calls at their spawns. |
| Queued | The pool lock gives one thread the right to start each task. The caller runs the first task and can take back unstarted tasks. If the queue fills, the caller takes the excess. |
| Running | The selected thread runs the original bundled function once. It may block in the host call. No read is replayed after it starts. |
| Cancelled or timed out | A [deadline group](#file-read-deadlines) observes expiry during a wait. Only private tests can also signal a wake. Every invocation publishes its own result. |
| Complete | After a thread finishes writing a result and buffer, it signals completion. The caller waits for every invocation, including after an error. |
| Joined | The caller performs the original implicit joins in spawn order. The first typed error propagates. No worker can touch these frames or buffers after the wait. Ordinary scope cleanup runs once, including on an error exit. |

A refused group cannot be partially submitted. Once admitted, the bounded
pool can run tasks in any order even if the caller eventually takes them all
back. Fatal traps retain their existing termination semantics. Writes,
opens, closes, renames and resizes remain on the caller.

**Private cancellation tests.** The parallel read flag alone leaves
ordinary deadline behavior unchanged. A test host may lend a wake descriptor and an absolute monotonic
deadline until the group returns. Before dispatch, a stop observed before,
between or after identity queries is latched for the whole group. If both are
observed at one check, cancellation wins over timeout. A later wake cannot
replace an already observed timeout. After dispatch, each read checks for a
stop independently. An OS call already in progress may block past the
deadline. Bytes read and cursor progress survive a racing wake. A denied
capability keeps its normal error. The adapter records a stopped read's
specific outcome in its private slot and the bundled call returns
`fs.Error.ReadFailed`. This adapter does not change public
[read deadlines](#file-read-deadlines).

The opt-in assumes that the contents, sizes and read-relevant metadata of all
underlying files remain stable for the group, including against modifications by
other processes. There is no snapshot or lock of the file contents. Within that
assumption, the byte results, typed errors, file positions and private buffer
effects agree with sequential calls. Ordinary reads can update access times
according to the filesystem's policy. The option permits the times and relative
order of these access-time updates and other external observations of when the
reads occur to differ. Neither modification-time stability nor the descriptor
identity check fixes access-time ordering. Callers requiring that ordering or
sharing the files with concurrent modifiers must use the sequential behavior.
The default contract and sequential fallback continue to preserve existing
spawn and join ordering.

**Reporting.** The version 3 `crank effects` report includes an optional
`conditional` object on every eligible spawn entry. The
[task report reference](../reference/function-effects.md#file-read-pairs)
describes the fields and the `file_pair_excluded` explanation for reads
outside an eligible group. The report uses the same checked-IR selector as the native
build. The backend decides from checked IR and runtime guards independently
of the report. The following excerpt shows the default scheduling and the
opt-in conditions for a pair.

```json
{
  "runs": "caller",
  "conditional": {
    "kind": "guarded_file_read_pair",
    "companion": "second",
    "companion_line": 11,
    "condition": "--parallel-file-reads, hosted Linux or macOS with at least two threads, enabled executor, no memory limit, read rights on both handles, distinct regular held files verified by device and inode, available worker",
    "fallback": "caller in spawn order"
  }
}
```

Larger groups use `"kind": "guarded_file_read_group"` and a `companions`
array of the other spawns in source order. Each item gives `task` and `line`.
The existing `because`, `file_read` and identifying fields retain their
meaning. A static report neither evaluates descriptors nor measures actual
worker participation. Use `--build-facts` to see the selected candidates in
`build.json` under `guarded_file_reads` when the build contains eligible groups.

**Required evidence.** Demonstrate both actual worker participation on distinct
regular files and caller fallback on aliases (including hard links) and uncertain
identity. Compare bytes, typed results and subsequent file positions to sequential
results on all four backends, including first-error propagation after all reads.
Keep the existing file-effect ordering fixture passing. Verify function and C
emission reuse, including transitions from an eligible group to an inline-effect
scope, and confirm ordinary artifacts omit the guard and remain byte-identical.
Test threaded debug and release builds and unsupported-platform fallback, with
sanitizer and count-gate evidence in CI. Measure elapsed time and instructions on a
read workload before asserting a performance improvement. The default stays
sequential until the experiment's behavior and evidence have been reviewed.

**Suspension (later, strategy C).** For many waits on few threads a task must give its
thread back. Concurrency-design 5.3 already chose the portable mechanism: an inferred
`suspends` effect, functions that reach a suspending primitive are compiled to state
machines, their frames live in an arena passed to the executor, and calls to them are
error-valued (`allocation failed` at the `try`). This note adds how a wait reaches the
host:

- A suspending primitive (`net.read`, `net.accept`, `time.sleep_until`) asks the
  host for a readiness handle, saves the frame and returns to the executor's loop.
- The executor's loop asks the host which handles are ready and resumes their tasks in
  spawn order among the ready ones (deterministic tie order).
- Natively the loop is `epoll` on Linux, `kqueue` on macOS and the BSDs, and an I/O
  completion port on Windows. Under WASI 0.2 it is `wasi:io/poll` `poll` over a list
  of pollables. On the plain `env` host it is one new import with the same shape.

No `async` keyword and no `await` sigil: the effect is inferred and shows in
`crank effects`, and the capability argument (`net.Connection`, an executor that can
suspend) shows it in the signature.

### 3.3 Capability flow into tasks (proposal)

The current [guest network API](../../tools/connected_stream/README.md)
lets all four backends claim a preconnected stream, request a single
connection or use ordered grants via `--network`. The reusable connectors,
listeners and task transfers below are proposed extensions.

A task sees only its arguments (no inheritance, concurrency-design section 3). So:

- To give a task one file, move or lend `mut` its `host.FileAccess`.
- To let many tasks open files beneath one directory, lend `ref` the
  `host.DirectoryAccess` (`Shareable`); each task opens its own `FileAccess`, which it
  then owns.
- `core:net` (phase C) follows the same split: `net.Connector` (may open connections to
  the addresses it allows) and `net.Listener` are `Shareable` and have no position; a
  `net.Connection` is a stream with a position and is moved to exactly one task. Each
  comes from the `Host` and needs the permission `network`.
- To give a task less, pass less: `fs.read_only(files)`, `net.only_to(connector,
  address)`. Attenuation is a value operation; no task can widen what it got.

### File read deadlines

On native Linux, `io.read_cancellable` on standard input and
`fs.read_cancellable` on an open file can wait for an exclusively read
pipe or FIFO with a live monotonic token from `time.cancel_after`.
Neither call needs a build flag. Standard input requires no file grant.
Exclude other readers through every descriptor while waiting. The wait
keeps the original descriptor flags, even for nonblocking input. Expiry
before reading reports `DeadlineExceeded` and leaves the destination
untouched. Retry with a fresh token. Queued bytes are delivered before EOF.
Regular files and terminals keep ordinary read behavior and may block
past the deadline. A completed read still reports its byte count.

The Linux interpreter also waits for exclusively read pipes and FIFOs
through `fs.read_cancellable`. For live `crank run` sessions it also waits
on standard input through `io.read_cancellable`. The command uses the same
descriptor for ordinary reads, whole-input reads and timed reads so Python
cannot buffer a suffix beyond the next readiness check. The interpreter
rechecks the same deadline after reported interruptions and before consuming
queued data. It cannot interrupt a blocking call or retries inside Python.
JSON mode and embedded standard input callbacks check the token before
dispatch.

The interpreter checks a live monotonic token before each file read attempt
for both `fs.read_cancellable` and `fs.read_at_cancellable`. Linux checks
again after inspecting the file kind. A reported interruption retries with
the original deadline and, for a positioned read, the same offset. On
Windows a positioned read checks again after seeking on the temporary
handle and releases that handle even on expiry. EOF, successful reads and
hard errors keep their results. Regular file calls can still block past
the deadline.

On hosted native Linux, ordinary `fs.read_cancellable` on a regular
file and `fs.read_at_cancellable` recheck a live deadline before each
read attempt, including retries after interruption. Positioned reads
retry at the original offset. A completed read keeps its result. The
deadline cannot interrupt a blocked call.
An active task file slot retains its own wake and deadline protocol.

For a nonempty sequential or positioned read on a regular file, a live monotonic
deadline can also bound retries on a page cache miss. On Linux 5.11 or
later the interpreter uses `os.preadv` with `RWF_NOWAIT` when the required
OS functions are available. The native runtime uses `preadv2` with that
flag on supported glibc builds. A native task read with both a deadline
and a private wake descriptor checks the wake before retries and read-ahead.
It waits for either a wake or the next retry using `ppoll` without consuming
the signal. A wake can therefore end a wait after a cache miss. A completed
read keeps its result. Tasks with only a wake descriptor keep the ordinary
read path. Each timed attempt uses the same absolute deadline.
Positioned reads retry at the original offset. Sequential reads use
[the kernel cursor](https://man7.org/linux/man-pages/man2/preadv2.2.html)
with offset `-1`. A zero-distance cursor query on a cache miss locates
the read-ahead hint. A short read or EOF completes the operation.

On a cache miss the runtime requests read-ahead once for at most 64 KiB,
then sleeps for at most one millisecond or the remaining budget between
attempts. The hint does not guarantee progress. A filesystem that declines
the flag, a failed cursor query or a failed hint selects the ordinary positioned read with a fresh
deadline check. Metadata queries, the hint and the fallback syscall can
still block. No background reader retains the destination or descriptor.

On native Linux and in the interpreter, `fs.write_cancellable` also checks
the same monotonic deadline before each write attempt, including retries
after a reported interruption or a short write. Expiry stops the remaining
writes with `DeadlineExceeded`. An accepted prefix stays written. A completed final write or a write error
keeps its result, even if the deadline elapsed during that syscall.
This cannot shorten a blocked syscall or interrupt retries internal to
Python's `os.write`. The [scripted write test](../../tests/support/file-write-deadline.c)
covers each of these boundaries without relying on scheduler timing.

For live Linux interpreter output, `io.write_stream_cancellable` can
wait on a full stdout pipe or FIFO until a monotonic deadline. Use
`crank run` without `--json`, with one writer through all aliases of the
pipe and stable pipe capacity. Each readiness notification permits one
write of at most `PIPE_BUF` bytes. A short write, reported interruption
or would-block result starts a fresh wait for the remaining bytes at
the original deadline. Descriptor flags stay unchanged.

A completed final write succeeds. An accepted prefix stays written on
failure, and retrying the whole message can duplicate that prefix. The
64 KiB interpreter output budget counts the requested bytes even if a
write times out. Handle a timeout before returning from a fallible main
because its default error report can itself block on stdout. This wait
does not cover stderr, embedded callbacks or an ongoing system call.

On hosted Linux with glibc, `io.write_stream_cancellable` can also wait on
a full native stdout pipe or FIFO. Keep the reader open, capacity stable
and stdout exclusively owned, including all aliases and other processes.
Use the normal byte stream on descriptor 1. Start with an empty buffer
for a deadline that covers only the requested bytes. Earlier `print`
output of up to `PIPE_BUF` pending bytes gets a separate readiness check
before flushing. The runtime holds the stdout lock across that flush
and subsequent bounded writes. It rechecks the original deadline after
readiness, interruptions and partial progress, without changing file flags.
A failed flush reports `OutputFailed` and is never replayed by this call.

A busy stdout lock, an oversized pending buffer, a nonstandard stream,
stderr, non-pipe destinations and other C libraries retain ordinary stdio
and may block. A reader disconnect observed by the poll reports
`OutputFailed`. A disconnect racing a write keeps the host's SIGPIPE
behavior. No signal disposition changes. A deadline reached before a
pending flush leaves the earlier bytes buffered. A later print, error
report or exit flush may still block until the reader drains the pipe.
The [scripted probe](../../tests/support/stdout-deadline.c) checks the
ordering and retry boundaries.

On hosted Linux, macOS or Windows, use
`crank build --target native --file-read-deadlines` when the task has
exclusive read access to the held input. The timed wait supports a FIFO on
Linux and macOS and a synchronous byte pipe on Windows. Keep other readers
away from the pipe for the duration of the call, including through duplicated
descriptors and from other processes. If another reader takes the available
bytes after the readiness check, the read can block past the deadline.

On Linux a FIFO writer can disconnect and a new writer can reopen the
same FIFO before the reader acts on the hangup. The timed path checks
the queued byte count with `FIONREAD` on hangup. A drained hangup returns
EOF even if an idle writer has already reconnected. Queued bytes still
take the ordinary read path. A failed queue query reports `ReadFailed`.
An interrupted query rechecks the original deadline, as does a completed
query before EOF or a read. No file status flags change. The
[reconnect test](../../tests/support/cancel-fifo-reopen.c) exercises both
the public deadline-only case and the private cancellation wake. This
does not extend the option to arbitrary file calls or interrupt an open
or a regular-file syscall already in progress.

```crk test no-run
import "core:host"
import "core:fs"

error Error { include fs.Error, include task.Error }

fn read(file: mut host.FileAccess, data: mut []u8) -> Error!usize {
    return try fs.read(mut file, mut data)
}

fn main(system: Host) -> Error!void {
    mut file = try fs.open_path(system.anywhere, "held")
    defer fs.discard(move file)
    mut data = [1]u8 { 0 }
    try task_scope tasks = task.scope(task.sequential(), task.Policy.join_all) {
        time.cancel_after(tasks, time.monotonic(system), time.from_millis(100))
        let input = try spawn tasks, read(mut file, mut data)
    }
}
```

The forwarding function includes both error types so the implicit join can
propagate a file error or `DeadlineExceeded`. Keep the scope to the deadline
and one spawn, with simple mutable names for both arguments. An explicit
`task.parallel(host)` executor also works, but this read stays on the caller.
The option adds no permissions or workers. A sequential scope needs no
thread grant. The build rejects programs with no eligible scope and rejects
`--memory-limit` and `--emit c`. Build facts record `file_read_deadlines`
when enabled.

For a positioned read, add a third parameter `position: u64` to the
forwarding function and use `return try fs.read_at(mut file, mut data, position)`.
Pass a literal or simple name at the spawn. The captured value must be
independent of all mutable loans in the group. A positioned read leaves the
cursor unchanged and needs a regular file. It fails on a pipe without
waiting for data. The same rules apply to [mixed groups of cursor and
positioned reads](../../tests/fixtures/task-file-deadline-at.crk).

For [several reads sharing a deadline](../../tests/fixtures/task-file-deadline-group.crk),
enable both options together. Build from the repository root with

```sh
./crank build tests/fixtures/task-file-deadline-group.crk --target native --threads 2 --parallel-file-reads --file-read-deadlines --build-facts -o outputs/deadline-group
```

This combination requires at least one eligible deadline group. In a
`task.parallel(host)` scope with `join_all`, set one deadline and spawn
two to eight tasks forwarding `fs.read` or `fs.read_at`. Use simple names,
disjoint loans and implicit joins. The [placement and held-file checks](#t3a-guarded-read-pairs)
apply. A pipe or duplicate identity keeps the whole group on the caller in
source order. Exclude competing pipe readers even on fallback. Stable,
distinct regular files may run together when access times can be reordered.
Ordinary guarded groups and single-read deadlines still work in the same build.
Build facts record `file_read_deadline_groups` for the combined flags.
The per-spawn `guarded_file_reads` list covers ordinary groups only.
The separate `guarded_deadline_reads` list identifies eligible deadline
spawns and their peers. Each list appears only when nonempty. Neither
list establishes that a worker ran.

The caller captures every spawn gate before any group read. A gate that
has expired skips the call. A live gate still checks file rights. If the
deadline expires during the identity checks, no worker starts for this
group. Each admitted read uses the original absolute deadline, including on
caller fallback. After dispatch, one read may finish while another expires.
Bytes read and cursor positions survive. The caller collects all results
before propagating the first error in spawn order. No read is replayed.

The deadline limits the wait for input after open. Each check uses the
original deadline. No wake descriptor is opened. A test clock never advances
while waiting. A ready read may win a race with expiry, and a regular-file
syscall already in progress can still block. Device types other than regular
files and supported pipes fail with `ReadFailed` on this path. Scopes with extra work,
explicit joins and ordinary file calls retain their default behavior.

### 3.4 Cancelling I/O that is in flight (proposal)

Concurrency-design question 2 decided the shape: a derived capability, not an extra
parameter on every call. `let files = try fs.cancellable(files, cancel)` returns a
`DirectoryAccess` (and `net.cancellable` a `Connector`) whose operations stop when the
token is cancelled or its deadline passes, and fail at their own `try` with
`io.Error.Cancelled` or `io.Error.DeadlineExceeded`.

- **Native, blocking.** The derived capability owns a wake descriptor polled together
  with the file or socket: `eventfd` on Linux, an `EVFILT_USER` event on macOS and the
  BSDs, `CancelIoEx` with an event on Windows. Cancelling the scope writes to it. Regular
  files on Linux do not block in `poll`, so a file read is cancelled between host calls,
  not inside one; the reference text says so. Obtaining the descriptor can fail, so
  `fs.cancellable` is error-valued.
- **Suspension.** The executor drops the task's readiness handle and resumes it with the
  error; no descriptor is needed.
- **WASI 0.2.** Poll the I/O pollable together with a `wasi:clocks/monotonic-clock`
  pollable for the deadline. Plain cancellation without a deadline is seen at the next
  resume.
- **Partial work.** A write that was cancelled after some bytes went out reports how many
  in the error payload (question 5), so no caller loses data silently.

The private [read probe](../../runtime/c/c_cancel_file_read.h) uses Linux
`eventfd` and experiments with a nonblocking pipe on macOS. The wake lifetime
and guarded read pair tests passed on
[Linux](https://github.com/CristianNichifor/crank-lang/actions/runs/52443727342/job/162232834737)
and [macOS 26.7.3 on ARM64](https://github.com/CristianNichifor/crank-lang/actions/runs/52443727342/job/162232841175).
The [Windows check](https://github.com/CristianNichifor/crank-lang/actions/runs/52443727363/job/162232834785)
verified borrowed and overlapped pipe cancellation, interruption of a generated
read and the deadline-only path. These tests cover the named operations only.
During pipe
setup the host must exclude concurrent fork/exec until both descriptors are
close-on-exec. Keep both ends open until every reader and signaller has
joined. A regular-file syscall already in flight can still block.

The isolated [clock fixture](../../tests/fixtures/wasi-pollable-clock.wat)
subscribes to a one-millisecond duration through Wasmtime's WASI 0.2
provider. It borrows the resulting pollable for block and ready, then drops
the owner. A stale borrow traps. The [input fixture](../../tests/fixtures/wasi-pollable-input.wat)
polls an input subscription and timer together. Linux tests keep a pipe
writer open and verify the returned list indices for an empty pipe and a
readable one. An optional one-byte read uses the real `input-stream.read`
method when only the input is ready. A reported deadline takes priority.
Tests distinguish binary data (including zero and 255), an expired timer
and EOF after the pipe writer closes. Each call drops both subscriptions
before closing the input stream. Wasmtime rejects an attempt to close a
stream with a live subscription. These probes are isolated from the scheduler.

### 3.5 Relation to WASI 0.2 (proposal)

WASI 0.2 output is a phase D item. I/O inside tasks needs `wasi:io/streams`,
`wasi:io/poll`, `wasi:filesystem` and `wasi:sockets`. Preview 1, which `--wasi`
emits today, has files and `poll_oneoff` but no socket that can connect. So:

- File I/O in tasks lands on preview 1 first (blocking, on threads where the host has
  them), then moves to WASI 0.2 with the phase D slice; the preview 1 path is deleted
  then.
- Hosted Wasm uses an [`env` channel](../../HOST-ABI.md#network-channel) for
  launcher-granted connections. Preview 1 supports one [preconnected stream](../../HOST-ABI.md#wasi-socket) with `--wasi-socket` or one guest dial or accept with `--wasi-requests`.
  Direct socket resources are proposed for WASI 0.2.
- WASI 0.3 adds component-model async (`future`, `stream`) (unverified). When it is
  stable, the suspension loop of 3.2 maps a suspending primitive to a component async
  call instead of a pollable; the source does not change.

## 4. Build order

Each slice ships with differential fixtures on the interpreter, native, Clang Wasm and
Direct Wasm, rejection fixtures for its diagnostics, the count gate on existing benchmarks
(artifacts of programs that do not use the slice stay byte-identical), and runs in CI on
Linux, macOS and Windows. Where a slice is native only, the Wasm backends prove the
sequential result of the same fixture.

| Slice | Scope | Exit |
| --- | --- | --- |
| T1 | Windows pool: a Win32 thread branch in `runtime/c/c_runtime.h` beside pthreads | every threaded fixture passes with `--threads 4` on the Windows runner; Linux and macOS unchanged |
| T2 | Words for what may cross: `task.Givable` and `task.Shareable` in `base:task`, derived from fields; `core:host`'s `Shareable` deleted; diagnostics name the missing property | rejection fixtures for each row of the table in 1.2 name the property; no change in emitted code |
| T3a | Opt-in guarded groups of two to eight independent regular-file reads (section 3.2) | actual worker use and caller fallback, agreement with sequential results on four backends, reuse and sanitizer checks, measured count and elapsed time; conditional report metadata |
| T3b | Further tasks with exclusive host tokens (T-3); arena opening inside a task (slot table lock) | [Literal writes](#guarded-writes) and [groups of 2 to 32 file operations](#parallel-file-io) have opt-in contracts. Other file effects still need ordering, failure and cancellation decisions, four-backend fixtures and a clean TSan run. |
| T4 | Cancellable blocking file I/O: `fs.cancellable`, wake descriptors on three OSes | a read blocked on a pipe ends with `task cancelled` within the documented bound on Linux, macOS and Windows; no descriptor leaks; Wasm fixtures show the error at the next call |
| W1 | Clang Wasm threads: `--threads N` for `--wasi` (wasi-threads under Wasmtime) and the `env` host (Node workers), fallback to the caller | threaded and non-threaded runs print the same bytes on Linux, macOS and Windows; module without `--threads` unchanged; 200-run allocator stress in the nightly lane |
| W2 | Browser host: entry in a worker, cross-origin isolation documented in HOST-ABI.md | the JavaScript glue test runs a threaded fixture in a headless browser, or is listed as not covered with the reason |
| W3 | Direct Wasm threads: shared flag, atomic opcodes, locked free list, per-instance stack pointer | same fixtures as W1 on Direct Wasm; count gate on single-threaded Direct Wasm unchanged |
| N1 | `core:net` with blocking sockets natively and on WASI 0.2 (needs the phase D WASI 0.2 slice); `net.cancellable` | an echo fixture with one listener task and several connection tasks gives the same transcript on native and WASI 0.2; preview 1 requires the host to connect first |
| S1 | Suspension (concurrency-design C7) with the host readiness loop: `epoll`, `kqueue`, completion ports, `wasi:io/poll` | 10,000 suspended connections on one thread on four backends; functions without the effect emit identical bodies |
| S2 | `core:sync` channels under the recorded constraints | fixtures with one sender and one receiver give the same result under both executors |

Order and dependencies: T1 to T4 need nothing new from outside and come first. W1 needs
T3a and the applicable T3b decisions only for its I/O fixtures. N1 waits for the phase D WASI 0.2 slice and the phase C
`core:net` API review. S1 comes after N1, because suspension without a network has no
user. W3 and S2 can move if a benchmark or program asks for them earlier.

## 5. Open questions, each with a recommendation

1. **May the program choose its thread count, or only the build?** *Recommended: only the
   build (`--threads N`) for now.* The program cannot know the deployment's cores, and a
   second knob invites two sources of truth. Reopen if a library needs fewer threads than
   the build gives, with `task.parallel(host, at_most: n)` as the form.
2. **Names for the two properties.** `Givable` and `Shareable` read as plain English and
   say what the checker asks: may I give it to a task, may tasks share it. Rejected:
   `Send` and `Sync` (jargon from another language, and `Sync` says nothing about
   sharing), `ThreadSafe` (too vague, it hides which of the two is meant). *Recommended:
   `task.Givable` and `task.Shareable`.*
3. **The word that marks a C function safe on several threads.** *Recommended:
   `threadsafe` placed where the interop design puts declaration words, for example
   `extern "C" threadsafe fn crc32(...)`*, decided with the interop slice that first needs
   it, so the syntax matches the other declaration words.
4. **Wasm threads now or after WASI threads are stable?** *Recommended: build W1 after
   T1 to T4, in the host-import shape of 2.2.* The shape survives a change of the WASI
   standard because only the import's spelling changes, and the sequential fallback keeps
   every host working.
5. **What does a cancelled partial write report?** *Recommended: `io.Error.Cancelled`
   carries the number of bytes written*, so a caller can resume or roll back; an error
   without it would lose data silently.
6. **Should blocking I/O tasks get their own threads beyond `--threads`?**
   *Recommended: no, not before a measurement.* Start with one pool (P11 as today);
   if a fixture with more blocking tasks than threads shows compute starved, add a
   separate bounded pool for tasks the compiler marks as blocking, chosen by the build.
7. **Order of tasks that finish together in the suspension loop.** *Recommended: resume
   ready tasks in spawn order*, so traces and the interpreter's seeded runs are
   reproducible; a fair rotation is only needed if a measured starvation case appears.
8. **Does a threaded Wasm module refuse to load on a host without shared memory, or
   carry a sequential copy?** *Recommended: refuse to load, and ship the non-threaded
   build as the fallback artifact.* Two copies in one module double code size for a
   case the deployer already knows about.
