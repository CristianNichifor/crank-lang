# Wasm worker handshake probe

This standalone prototype exercises the `env.start_worker(start, argument)`
proposal from [threads and task I/O, section 2](../../../docs/design/threads-and-task-io.md#2-wasm-threads).
Run it offline with Python, Clang, LLD, LLVM objdump and Node available.

```sh
python3 tools/checks/wasm_thread_probe/run.py
```

The script builds plain and shared-memory Wasm modules from the same C
fixture, including a pair linked with a compiled Crank export. It also
runs a private Direct Wasm pair. It records compiler versions, disassemblies
and test results in
`outputs/wave2/wasm-thread-probe/`. The Node process has a 30-second watchdog.
The Linux x64 and arm64 Wasmtime jobs also run these Node checks and
archive their outputs with the correctness evidence. Live Chromium and
legacy WASI runs require separate executables and remain local checks.

The Node handshake tests cover the following cases.

- A positive start result creates a real Node worker. Both instances use the
  same imported shared memory. Each performs 1,000 atomic additions and the
  worker signals completion with `memory.atomic.notify`. The caller verifies
  the expected sum and a per-participant count. The worker reports its Node
  thread ID, instance stack pointer and address of a live C stack slot.
  The caller checks that the stack slots lie in separate reserved regions.
- A separate pair of modules invokes the same freestanding Crank function
  in each job. A real worker, caller-only fallback and a scalar module all
  agree with an independent sum. Cancellation after the first peer effect
  isolates the worker's first Crank result.
- Two separately compiled Crank jobs update disjoint borrowed slices.
  A scalar oracle checks every word and surrounding guards during fallback,
  cancellation before entry, partial completion and reuse.
- A generated Crank task group captures disjoint slices on the caller's
  stack. A Node peer runs the second compiler-generated thunk and publishes
  its result. A duplicate claim fails. The same program passes on startup
  refusal and with an ordinary scalar Wasm build.
- Consecutive groups reuse one peer and the same frame addresses. Stale
  requests cannot claim a later group. After the last generation completes,
  all later pairs execute in source order on the caller.
- In two-worker builds each slot has its own generation-tagged ticket.
  A 1,024-group test alternates all four refusal combinations and rejects
  stale and wrong-slot deliveries. Cancellation of either pending peer
  retires both pending tickets, including at the final generation.
- A claimed final ticket in either slot still prevents submission and serial fallback.
- A complete counter cycle exercises 65,535 refusals, followed by 65,537
  serial groups without resetting shared memory.
- A worker exits cleanly after publishing completion but before sending its
  report. The host rejects the operation after teardown, preserves both
  participants' effects exactly once and allows a new generation to run.
- A negative start result means startup was refused. The guest runs both jobs
  on the caller, with the same sum and no worker participation.
- A host that claims the pending job and then reports refusal cannot trigger
  duplicate work. The caller joins a claimed job. A real refusal closes the
  pending slot before running the second job locally.
- After accepting startup, a worker can report failure before job entry by
  calling `cancel_peer`. The caller wakes without replay. A simultaneous host
  refusal cannot reclaim an already cancelled job.
- An explicit host cancellation after the first addition releases a paused
  peer and preserves its first effect. The cancellation is visible even
  when it arrives before the caller starts waiting.
- An accepted worker deliberately stalls. The caller waits on the completion
  word for at most 200 ms and reports failure with only its own job in the
  shared counter. The host terminates the worker and verifies that it has
  exited. Accepted work may have observable effects, so replay is unsafe.
- A deliberately delayed worker is released only after the guest's timeout.
  The atomic pending-to-running transition fails on the cancelled job, and
  the late worker reports rejection without changing the job counter.
- A worker paused after one atomic addition races with caller cancellation.
  Its partial effect remains visible, and releasing the barrier after the
  timeout produces no additional effects in this test.
- A worker paused after all additions but before publishing completion is
  released after cancellation. Its completion transition fails, preserving
  the cancelled state even though all additions have happened.
- Duplicate entries cannot claim running or terminal jobs. A fresh worker
  reuses a cancelled slot in the same memory only after the previous worker
  has exited. Nested submission returns `-2` before writing job state.
  Only the owning host restores the idle phase after teardown.
- A persistent Node worker and instance process 32 submissions using the
  same slot. Every third submission is cancelled after its first addition.
  Delayed entry and cancellation messages from the previous submission
  precede each new entry. Their reports cannot release the new job.
- Two persistent peers compete for a single submission. Exactly one claims
  the job. A third request runs locally when both worker stacks are occupied.
  A shutdown drains an earlier message, then a replacement worker reuses the
  retired stack while the other peer continues running.
- A persistent peer pauses with a live guest stack marker while its caller
  grows shared memory twice. The second job is cancelled. A third job
  completes after the host reaches the memory limit and further growth fails.
- The last available generation succeeds once. Further submissions return
  `-3` without modifying the retired slot.
- Import checks verify rejection of unshared memory and a shared memory with
  an incompatible maximum. The scalar module has no imports, a plain memory
  and the same result. LLVM disassembly confirms that atomics are emitted only
  for the threaded fixtures.

The local run passed on Linux x86-64 with Clang/LLVM/LLD 22.1.8 and Node
25.1.0. The evidence establishes the Node handshake and shared-memory
compatibility of this fixture. It uses a fixed start selector, fixed stack regions, up to two Node peers, and bounded synchronous guest waits.
Each submission uses pending, running, completed and cancelled
states, with atomic compare-exchange for ownership and terminal transitions.
The caller and worker can independently observe completion, but the host
retains shared memory and each peer stack until that worker exits. A separate
bounded report wait and termination in `finally` protect host teardown.
An in-flight atomic effect can race with the cancellation check, so the
cancelled state cannot by itself authorize memory reuse or replay. The
partial-effect tests use controlled barriers rather than assuming a worker
will start at a particular time.

## Try a local Crank program

For a single execution, use [`crank run-wasm-workers`](../../../docs/reference/wasm-workers.md).
Select `--wasm-backend direct` to run the [Direct pool](direct-pool.md).
The [differential test runner](program.py) accepts a trusted local entry
file. From the repository root, substitute your program for the example
path. Use `--run` for one execution. It compiles only the threaded module
and prints its signed result, submission count and worker thread ID as JSON.
The exit code reports host success even for a nonzero Crank result.

```sh
python3 tools/checks/wasm_thread_probe/program.py --run tools/checks/wasm_thread_probe/spawn_pair.crk
python3 tools/checks/wasm_thread_probe/test_program.py
```

Without `--run`, the runner compiles the program in a temporary directory, then executes
three independent runs with fresh memory. It compares ordinary scalar Wasm,
a shared module with every worker start refused, and the same shared module
with a real Node worker. A successful comparison prints JSON containing
the three i32 results, the number of submitted groups and the worker thread
ID. The command returns zero for agreement even when the program's own
result is nonzero. A refusal, trap, timeout or mismatch fails the command.
The runtime checks that at least one group ran, both shared paths submitted
the same number of groups and every accepted submission returned an
ordered completion report from the peer.

The supported subset has `main(host: Host) -> i32`, a reachable
`task.parallel(host)` and one or more group sites. Each site must have
at least two adjacent spawns eligible for the compiler's pool. Groups may repeat
and alternate on one worker and shared memory. Each group must join before
the next submission, so a spawned job cannot start another group, even
through helper functions. Use direct,
nonrecursive functions on integers, floats, booleans, fixed arrays, slices,
atomic cells and plain records with integer, float and boolean fields.
The runner checks the lowered call graph and task report. It rejects
host effects beyond thread selection, foreign code, user exports,
unsupported instructions and types, and programs whose generated C
does not match the reported group widths and task count. Clang must
report static stack use totaling at most 16 KiB per build. The host checks
that static storage and the caller stack fit below the join word.

The test runner shares the experimental command’s compiler and runtime. It does not sandbox
source code, provide a general task scheduler or change `crank run`.

## Compiled Crank work

The runner uses the freestanding C backend to emit [contribution.crk](contribution.crk)
and links the generated translation unit with the harness in
`crank-scalar.wasm` and `crank-threaded.wasm`. Each participant calls the
Crank export once per index from 1 through 1,000. The C harness adds each
result to the shared total atomically in the threaded build. The independent
sum of squares plus one per index is 333,834,500 per participant. The
cancellation case expects the full caller contribution plus exactly 2 from
the worker. The fixture's own four-backend check can also run separately.

```sh
./crank test tools/checks/wasm_thread_probe/contribution.crk --backend all
```

The buffer variants compile [left_job.crk](left_job.crk) and
[right_job.crk](right_job.crk) independently. Each freestanding C unit
defines three libc helpers. The probe gives the second copy distinct
names at compile time. The caller and peer each borrow up to 1,000
mutable u32 values at fixed offsets 73,728 and 77,824. The harness
rejects an oversized count or a different state address before dispatch.
It keeps the loans until worker teardown. Each job adds an index-dependent
value to its own slice so duplicate execution changes the result. A Node
test verifies every word, including untouched gap and edge guards.

The four-backend fixture submits the same functions through sequential
Crank tasks on adjacent slices. In the threaded Wasm probe the C harness
still owns dispatch, synchronization and cancellation. A production
threaded Crank scheduler and a shared allocator remain open.

```sh
./crank test tools/checks/wasm_thread_probe/buffer_pair.crk --backend all
```

### Generated task group

[spawn_pair.crk](spawn_pair.crk) calls `task.parallel(host)` and joins two
spawns. The runner compiles the same hosted C output twice. The scalar build
keeps the usual Wasm runtime. In the threaded build, the probe includes
[c_wasm_tasks.h](../../../runtime/c/c_wasm_tasks.h) after the runtime to select the compiler's
existing task frames and provide a private two-thread implementation of
`uni_task_group`. The compiler emits the capture, task thunks and join code.
The probe checks for one thunk per spawn in generated C and indirect dispatch in
the threaded Wasm disassembly.

The caller runs all but the last task in source order. An atomic word at
offset 65,536 publishes the last task's address in the low 16 bits and its generation in the
high 16 bits. The compiler-generated frame lies in the caller's first
memory page. The peer must claim the exact address and generation before
reading the frame. It publishes completion after its final frame access.
A refusal lets the caller attempt the same claim. Delayed notifications
cannot complete a wait for another generation.

Each Crank invocation joins 16 groups over the same pair of slices,
checking the cumulative sum at every join. Node invokes it twice in each
of three modes. One refuses every request, one sends all 32 to the same
worker, and one interleaves worker execution with 11 refusals. The host
queues earlier tickets ahead of valid requests for reused addresses,
checks the order of every reply and drains the worker before teardown.

[spawn_three.crk](spawn_three.crk) joins four groups of three tasks on
disjoint slices and checks the final values and guard elements. The host
can cancel an unclaimed ticket by atomically replacing it with a cancelled
state. Cancellation traps the owner and retires the memory. It cannot
interrupt a running thunk. A Node test accepts the first group, cancels
the second and delivers its ticket late. Neither that ticket nor a duplicate
can claim the cancelled frame.

The bridge permits one outstanding group. After the 65,535th ticket
completes, the join word stays at its terminal value. Every later group
runs on the caller in source order, including across
later calls with the same memory. This holds whether the worker accepted
the final ticket or the caller reclaimed it after refusal. A pending or
claimed ticket cannot enable fallback. A failed join traps and the host
discards the memory after teardown. The fixture has no
allocation, guest cancellation, nested submission or host effects in the
task bodies. It exercises compiler lowering with a dedicated test runtime.
Ordinary Wasm builds remain sequential.

```sh
./crank test tools/checks/wasm_thread_probe/spawn_pair.crk --backend all
./crank test tools/checks/wasm_thread_probe/spawn_three.crk --backend all
```

## Node peer stacks and shutdown

The four-page Node fixture reserves page zero for the caller and page one
for the submission and host observation words. Each of the final two pages
provides a separate 16 KiB stack at its upper end. Before creating a worker,
the host atomically claims one of two reservation words at byte offsets
65,600 and 65,604. A synchronous construction failure returns the reservation
immediately. A live worker retains its reservation across job completions
and cancellation. Its exit event returns the reservation to the host.

Persistent peers process a shutdown request on the same ordered channel as
job requests. A peer returns from each earlier Wasm call and publishes its
report before closing the port. The owner waits for exit, with forced
termination as a last resort in this isolated test. The browser and WASI
fixtures use their own memory layouts.

The separate `growable.wasm` fixture imports four shared pages with a
six-page maximum. The owner grows memory after the worker publishes the
address of a local variable and reaches its first addition. Both instances
retain the same stack reservations. The owner keeps the original shared
views for synchronization and takes a fresh view for the new extent. The
worker uses a zero-page `memory.grow` after the barrier to refresh its
instance's view of shared growth. It checks the returned extent and
`memory.size` against the page count the owner published before waking
it. This covers a race observed in Node where the resumed instance still
reported four pages after the owner grew to five. The worker checks its
live marker and atomically increments a sentinel in the last word of memory. This also runs on the cancelled
path as test instrumentation, independently of the job counter. The
host verifies release of the original stack reservation through the enlarged
view after worker exit. This covers host-driven growth with fixed stack
addresses. Stack overflow detection and stack relocation remain open.

## Reusing a peer slot

The threaded fixture keeps a 29-bit generation and a 3-bit phase in one
atomic word. An idle slot starts at generation zero. On submission,
`run_jobs` advances the generation and enters initialization in one
compare-exchange. The host reads `generation(state)` during `start_worker`
and sends that token with the request. Delayed requests retain their
original tokens. The peer calls `worker_entry(state, token, pause_after)`.
Every claim compares phase and generation together, so even a queued
request that arrives while a new job is pending cannot claim it.

The threaded fixture exports `cancel_peer(state, token)` for the current peer job.
Only the caller or a participating instance with its own stack can enter it.
It returns 1 for the transition from pending or running to cancelled, and 0
otherwise. The winning instance writes 2 to the completion word (1 means
success), wakes the caller, and releases the test barrier. The caller still
executes its own job and returns -1 on cancellation or timeout. The owner waits
for the caller, any successful cancellation call, and a matching report
from the peer after it returns from Wasm (or worker teardown). Only then
can it call `release_slot(state, token)` to return a terminal slot to idle.
A cancelled phase alone cannot prove that a participant has stopped writing.
The persistent test uses a single ordered channel with one live submission.
The browser endpoint uses a fresh pair of workers per batch.

The sum measures correctness and worker participation. No speed or scheduling
claim follows from the test.

## Browser endpoint experiment

[The page module](browser.mjs) accepts the scalar and threaded probe binaries
as byte arrays. Run `run.py` first. From a secure same-origin page served at
the repository root, an example module invocation is

```js
import {runBrowserBatch, runBrowserProbe} from './tools/checks/wasm_thread_probe/browser.mjs';
const binary = async name => {
    const response = await fetch('./outputs/wave2/wasm-thread-probe/' + name + '.wasm');
    if (!response.ok) throw new Error('Missing probe binary');
    return response.arrayBuffer();
};
const scalar = await binary('scalar'), threaded = await binary('threaded');
console.log(await runBrowserProbe(scalar, threaded));
if (crossOriginIsolated)
    console.log(await runBrowserBatch(scalar, threaded, ['run', 'cancel-peer', 'run']));
```

For the threaded path, serve the page and module workers with cross-origin
isolation enabled (`Cross-Origin-Opener-Policy: same-origin` and
`Cross-Origin-Embedder-Policy: require-corp`). The page checks isolation
and shared memory support before creating two dedicated module workers.
Each worker independently checks isolation before instantiating the guest.
Once both are ready, the caller worker enters Wasm and sends its peer the
start request over a private message channel. Only the workers can block.
A normal job returns 1,001,000 in either mode.

`runBrowserProbe` submits one normal job. `runBrowserBatch` reuses both
instances for an ordered sequence of jobs. The page snapshots the shared
state only after receiving matching reports from both workers. It ignores
older reports and rejects future generations. Each new submission
acknowledges the preceding reports and lets the caller release the slot
before the next entry. The final slot retires with its workers.

The `cancel-peer` case deliberately cancels a pending peer before forwarding
its entry request. The caller still performs its own 1,000 additions and
returns -1. The peer reports a rejected claim. The following submission must
run with a fresh generation. This exercises cancellation at a fixed point.
It does not provide asynchronous interruption of running jobs. A batch
requesting cancellation requires workers and rejects before running any
scalar jobs if setup fails.

For normal jobs, setup refusal or a synchronous failure to clone the
first request selects the scalar binary. After submission, timeout, worker
failure or a later clone failure rejects the batch without replay. The page
requests termination of both workers and discards their memory. Each guest
wait lasts at most five seconds. A separate ten-second host timer covers
worker startup and reporting for the whole batch.

`run.py` also runs seventeen offline [browser adapter tests](browser.test.mjs)
using Node workers, structured cloning and real message ports. The adapter
simulates secure context and isolation flags. It cannot verify browser
headers, browser worker loading or page responsiveness on an actual engine.

### Live browser verification

Run the optional [browser test](browser-live.mjs) after `run.py`. Supply a
local Chromium executable and a Node installation that can resolve
`puppeteer-core`. If it is installed separately, point `NODE_PATH` at that
installation's `node_modules` directory. The test downloads nothing.
Additional browser flags may follow the executable path.

```sh
node tools/checks/wasm_thread_probe/browser-live.mjs /path/to/chromium
```

The test serves only the two probe modules, two binaries and three test
pages on an ephemeral loopback port. It verifies a single call and a
32-job batch per page. The isolated page cancels every third peer starting
with the second, checks each generation's counters and stack slots, and
requires the page timer to advance. A separate batch deliberately sends
the previous token on its second request and must fail without replay.
The unisolated and policy-denied pages must run normal jobs on the caller
and refuse a batch requiring cancellation. All pages must have zero live
workers after teardown.

This passed locally with Headless Chromium 158.0.8127.0 and Puppeteer Core
26.3.0 on Linux x86-64 on 2026-12-19. The local headless shell required
a process-specific sandbox exemption. The script leaves sandboxing at the
browser default. This is one engine on one host.

### Earlier single-call evidence

Before the batch extension, on 2026-12-19, Headless Chromium 158.0.8127.0 on Linux ran the local
probe five times in each of three configurations. For each configuration
we served the same two Wasm binaries and module scripts from loopback.

| Page configuration | Observed behavior |
| --- | --- |
| No isolation headers | Scalar fallback before worker startup |
| Both isolation headers above | Two dedicated workers with separate stack slots |
| Both headers plus `Content-Security-Policy: worker-src 'none'` | Scalar fallback after policy refusal |

Every call returned 1,001,000. During the isolated runs a 1 ms interval
on the page continued firing. Each threaded run reported 1,000 operations
per participant. After each group of five calls, the browser reported zero
live workers. These checks cover one browser on a local machine. They do
not establish latency, cross-browser support or production pool safety.

## Legacy WASI worker

Supply a local CLI with the preview 1 threads host. The default probe keeps
its Node-only dependency. The optional run fails if the host refuses the flag
or the guest traps.

```sh
python3 tools/checks/wasm_thread_probe/run.py --wasmtime /path/to/wasmtime
```

The [guest](wasi.c) imports `wasi.thread-spawn` and exports
`wasi_thread_start`. It submits one shared slot and checks the returned
thread ID against the worker's ID, the argument address, separate live
stack slots, 1,000 operations on each side and a sum of 1,001,000.
A caller-only replay fails these checks. Each invocation uses fresh memory.

On 2026-12-19 the guest passed 50 consecutive invocations with Wasmtime
36.0.6 on Linux x86-64. The 51.0.0 CLI rejected `-S threads=y`. Keep the
project's pinned component runtime unchanged. This check covers a legacy
host and one submission without a production allocator or pool.

## Private Direct Wasm pair

`direct.py` compiles the freestanding `contribution.crk` export once. The
ordinary module supplies the sequential result. The probe adds an entry
to the same encoder module for a caller and one persistent Node worker.
The export must use no linear memory or host I/O. Only the probe entry
uses shared memory, with a fixed 64 KiB page per instance.

The caller claims page zero and copies a passive data segment once. Its
atomic publication enables the worker to claim page one. Each job claims
a generation-tagged ticket, saves its first index in its own frame, and
adds one contribution before a two-party barrier. The frame stays live
until the remaining contributions are complete. Each participant runs
2–1,024 contributions with a wait of at most five seconds.

`direct.test.mjs` checks the per-page addresses and sequential sum across
32 consecutive generations and the final generation, 65,535. It rejects
stale and duplicate requests. A delayed worker loses its ticket on timeout.
A checked overflow on either participant leaves exactly one contribution
from that job. The host stops the worker and discards both instances and
their memory after failure, with no replay.

### Compiled recursive frames

`run.py` also builds [framed.crk](framed.crk) twice. The ordinary module
supplies a sequential reference. In the shared module every compiled
function that takes a frame checks the bottom of its claimed page before
lowering the instance's stack pointer. The module exports only
`claim_stack` and the ticketed `entry`. An ordinary C export wrapper would
reset the worker's pointer to the top of page zero.

The recursive helper keeps three 64-word arrays live. Every 31st index
propagates a typed error through the frames and recovers at the caller.
After both replies the test checks the arrays in each page and compares
the sum with the ordinary export and an independent formula. Special
inputs exercise stack exhaustion, out-of-bounds indexing and checked
multiplication on either participant after the first addition. The guard
area stays intact, and a trapped ticket prevents another submission.

The private path accepts a single trusted freestanding `u32` to `u32`
job. It rejects active data, allocation, host effects, extra entry points
and frames requiring alignment above 16 bytes or more than one stack.
Only the structural decoder recognizes the probe's six atomic encodings
for call renumbering and branch hints. The scalar optimizers and instruction
profiler still decline them.

## Remaining W1–W3 work

- Specify the production entry selector, import return semantics, and stack
  bounds and reservation, including memory growth, publication and module
  initialization with several instances. Define worker startup, completion,
  shutdown and failure propagation for the actual task pool. An accepted
  startup failure must preserve task effects and resource invariants. The
  real pool still needs cooperative shutdown and resource cleanup, including
  workers holding allocator locks. The probe has no such locks and uses a
  single slot with host-managed release. This leaves safe production forced
  termination and multi-worker slot ownership open.
- Implement the opt-in threaded compiler/runtime path, atomic operations,
  allocator locking and per-instance reentry protection. Verify all four
  backends and unchanged non-threaded production artifacts. Run allocator
  stress and actual platform tests in CI.
- Decide which hosts can support production worker startup given the
  legacy WASI interface's limited availability.
- W2 still needs browser verification in hosted CI and validation on other engines.
- The Direct pool covers bounded compute groups and integer atomics.
  Shared static storage, over-aligned frames and a synchronized allocator
  remain open. The private pair below the compiler interface is separate
  from the worker command.
