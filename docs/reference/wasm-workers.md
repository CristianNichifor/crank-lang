# Experimental Wasm workers

Use `crank run-wasm-workers` to run a trusted Crank program
once with up to eight Node workers. Clang Wasm is the default. Select
Direct Wasm with `--wasm-backend direct`. Ordinary `crank run` and
`crank build` keep their existing defaults. Worker I/O requires explicit grants.

Compute tasks may use checked mutable state and may trap or loop. The
worker build rejects reachable I/O, allocation, release, allocator mutation,
foreign calls and unknown effects, including effects reached through helpers
or cleanup. A rejection names the originating operation and its call chain.
The runner admits file and stream tasks through the separately checked
groups and grants described below.

Save this example as `sum.crk`. It computes the sums of two consecutive
ranges and returns zero when their combined result is correct.

```crk test
fn tally(limit: i32) -> i32 {
    mut sum: i32 = 0
    for i in 0..limit { sum += i }
    return sum
}

fn compute(executor: task.Executor, n: i32) -> task.Error!i32 {
    mut sum: i32 = 0
    try task_scope group = task.scope(executor, task.Policy.join_all) {
        let first = try spawn group, tally(n)
        let second = try spawn group, tally(n + 1)
        sum = try task.join(move first) + try task.join(move second)
    }
    return sum
}

fn main(host: Host) -> i32 {
    let result = compute(task.parallel(host), 17) catch return 1
    if result != 289 { return 2 }
    return 0
}

test "sum of consecutive ranges" { assert_equal(try compute(task.sequential(), 17), 289) }
```

Both backends need Node with shared Wasm memory and worker threads.
The first command also needs Clang targeting wasm32 and `wasm-ld` on
your PATH. Each command runs the program once.

```sh
./crank run-wasm-workers sum.crk
./crank run-wasm-workers sum.crk --wasm-backend direct
```

A successful invocation prints one JSON object, for example
`{"result":0,"submissions":1,"threadId":1}`. The worker ID may vary.

Use `--workers N` to set the maximum number of workers alongside the caller.
The range is 1 through 8 and the default is 1. Each group keeps at least
one task on the caller, so a pair uses just one worker regardless of the
limit. To run 32 groups of nine tasks on eight workers and the caller, use

```sh
./crank run-wasm-workers tools/checks/wasm_thread_probe/spawn_nine.crk --workers 8
```

With a limit above one, the result also includes `threadIds`, the IDs of workers
actually started. `threadId` identifies the first worker, and `submissions`
counts groups. Workers persist across groups in the same invocation.

The exit status is zero for a successful invocation even when the signed
Crank result is nonzero. A compilation error, unavailable worker, trap,
timeout or missing completion report fails the command. On a join timeout the
caller cancels all still-pending tickets before trapping. A worker that
already claimed the task can continue until the host stops it. The runner
discards the memory and never retries a failed invocation on the caller.
If a worker traps, it wakes the waiting caller and the command reports the
failed group number, starting at one. A caller trap cancels pending peers
before teardown.

Use `./crank run-wasm-workers sum.crk --timeout-ms 2000` to limit the entire
Node invocation to two seconds, including startup, execution and shutdown.
The compiler accepts 1 through 30000 milliseconds. The default is 30000.
This deadline excludes compilation. It stops all participants even when
the caller is busy inside Wasm. A timeout produces no JSON result.

## Shared counters and claims

Several tasks can share a `ref atomic.AtomicCell(T)` from `base:atomic`.
The worker build emits Wasm atomic instructions for load, store, swap,
compare-exchange and wrapping addition. The usual cell type and memory
order checks apply. The scalar build keeps single-threaded semantics.
[Float cells](../../tests/pass/atomic-float.crk) use integer atomic instructions
on the IEEE bits of `f32` and `f64`. Compare-exchange distinguishes signed
zeros and matches NaNs only by identical bits. Wrapping addition is integer-only.

Run a shared counter and a single-winner claim across eight groups with

```sh
./crank run-wasm-workers tools/checks/wasm_thread_probe/spawn_atomic.crk --workers 3
```

Four tasks per group increment the same counter and try to claim a second
cell. The program returns zero after checking all 320,000 increments and
one winner per group. Which task wins can vary. Avoid waiting for another
task to run, since the caller can execute several tasks in sequence.

Use [runtime-sized batches](work.md) when the number of jobs is known
only at run time. A fixed number of tasks can claim chunks from the same
batch and stop further claims without waiting for another task.

## Passing records between tasks

Move a local record into a spawn with `move` and collect its result with
`task.join`. Each field must be an integer, `f32`, `f64` or boolean. Keep shared atomic
cells in separate `ref` parameters. This [message and receipt example](../../tools/checks/wasm_thread_probe/spawn_records.crk)
checks each reply and assigns 48 distinct tickets across 16 groups.

```sh
./crank run-wasm-workers tools/checks/wasm_thread_probe/spawn_records.crk --workers 2
```

The [signal example](../../tools/checks/wasm_thread_probe/spawn_float.crk)
runs nine independent summaries per group. Each task uses a local array
of 32 `f32` samples and returns an `f64` sum and `f32` peak. The guest
passes floating-point values through typed Wasm memory. The host only
dispatches the frames. A cast of a NaN to an integer traps the invocation.

```sh
./crank run-wasm-workers tools/checks/wasm_thread_probe/spawn_float.crk --wasm-backend direct --workers 8
```

## Which programs can run

- Use `main(host: Host) -> i32` and `task.parallel(host)`. At least one
  parallel group must execute. When the project sets `[permissions]`,
  the library using `task.parallel` needs `threads`. Each group needs two or more adjacent
  pool-eligible spawns. Check the task report with `crank effects sum.crk --target wasm`.
- Use direct calls with integers, floats, booleans, fixed arrays, slices,
  plain records as above and `base:atomic` cells. Both backends reject
  worker-side allocation, foreign code, exports, nested task groups and host effects
  outside thread selection and the explicitly granted I/O below. Each checks its supported
  instructions and compares generated groups with the compiler's task report.
  A refusal ends the command before worker startup.
- Workers take tasks from the end of the group, starting with the last
  task. The caller runs the first task. On Direct Wasm, the caller and
  workers then share the remaining tasks, claiming one at a time in source
  order. Completion order can vary. On Clang Wasm the caller runs all
  remaining tasks in source order. The group joins before the next submission. After
  65,535 submissions, remaining tasks run on the caller so an old ticket
  can never claim a new frame.
- Clang excludes recursive calls. Shared memory is fixed at four Wasm
  pages (256 KiB). The last two pages contain eight separate 16 KiB worker
  stacks. The compiler checks static stack usage against a 16 KiB budget per
  participant. The join and shutdown waits have five-second limits.
  Each external tool has a 30-second default timeout.

## Independent file reads on Node

Clang and Direct Wasm on Linux, macOS, and Windows can run groups of two to
32 direct `fs.read` or `fs.read_at` calls, subject to the backend’s stack and
group checks. Use `task.parallel(host)` in a `join_all` scope with adjacent
spawns and implicit joins. Each operation requires its
own mutable file token and output storage. The group completes before the
caller uses those tokens or buffers again. A positioned read leaves its
file's cursor unchanged.

Grant each stable local regular file with a separate `--read-file PATH`.
The guest opens each grant once through `fs.open_path(host.anywhere, PATH)`,
using the exact path spelling passed on the command line. The runner opens
and pins the files read-only before starting the guest. Grants to the same
file identity, including hard links, fail before guest execution. Project
permissions still apply, including `anywhere`, `files`, and `threads`.

```sh
printf Ax > left
printf yB > right
./crank run-wasm-workers tests/fixtures/wasm-worker-file-reads.crk \
  --read-file left --read-file right
```

The example returns 131, the sum of the bytes `A` and `B`.
With file grants, `fileReadsByLane` counts successful nonempty read
requests on the caller first, then on each configured worker slot.
This pair produces `[1,1]` with the default of one worker.

### Other I/O grants

Both backends support regular-file read and stream grants on Linux, macOS,
and Windows. Directory grants use the [Node directory addon](../../HOST-ABI.md#node-directory-support-on-macos-and-windows)
on Windows and macOS. Repeat a path flag for each path the program needs. Use `--write-dir` to create writable files beneath
a granted directory. `fs.open_path` always returns a read-only handle.
The [concurrent write example](../../tests/fixtures/wasm-worker-file-writes.crk)
uses separate files and buffers. The runner checks each file handle and
verifies distinct regular-file identities before dispatch. Direct calls to
`fs.write` and `fs.sync` can join the same checked groups as reads.
If the identity or rights check fails, the group runs on the caller in
spawn order.

A `join_all` group can combine one direct `io.read` or
`io.write_stream` call, including their cancellable forms, with eligible
compute work or independent file operations. Node worker programs can
claim a preconnected stream or request explicitly granted TCP endpoints with
[`crank-stream --network --workers N`](../../tools/connected_stream/README.md#node-wasm-workers).
Native TCP scheduling uses
[parallel I/O](../design/threads-and-task-io.md#parallel-file-io).

| Flag | Grant |
| --- | --- |
| `--read-dir PATH` | Read access through a directory |
| `--write-dir PATH` | Write access through a directory |
| `--stdin` | Read inherited standard input |
| `--stdout` | Write inherited standard output |
| `--stderr` | Write inherited standard error |

On Linux and macOS, the caller can list a granted directory with
`dir.entries`. Files opened beneath the grant can be used in direct
`fs.size` and `fs.kind` tasks in the same kind of grouped scope. The
runner dispatches such groups when their handles refer to distinct regular
files. Listing and directory mutations run on the caller.

The stream flags also accept the spellings `--allow-stdin`,
`--allow-stdout`, and `--allow-stderr`. When the guest writes to
stdout, those bytes precede the JSON report on the command's stdout.
Project permissions still apply to every operation.

The invocation timeout bounds the entire Node process, including
worker startup and shutdown. Programs can use supported task
cancellation operations without an additional CLI grant.

## Preconnected TCP for Node workers

Use either `--backend wasm` or `--backend direct-wasm` with
`crank-stream --network --workers N`. The launcher owns and validates the TCP
session. The guest claims the channel once with `net.take`. A group can
schedule a direct network transfer beside eligible file work. Add
`--read-file PATH` for each regular-file read grant and `--clock` for
monotonic task deadlines.

The caller and workers share one claim and one operation slot in each
direction. A timed operation records the bytes it transferred before
returning. It can resume on the same connection. POSIX uses nonblocking
pipe descriptors. On Windows the launcher peeks at its private input pipe
and publishes the available byte count in a temporary directory outside
the guest grants. Only the guest reads the bytes, after checking cancellation.
The session timeout still bounds the guest process and relay.

### Independent TCP grants

With `--network --workers N`, both Node runners accept two to eight
[preconnected sockets](net.md#independent-native-grants) in a single guest.
Supply the primary socket and one or more additional `--grant-fd FD,PEER`
on Linux or macOS, or use the Windows framed handoff with `--grant-shared PEER`.
Every socket must be distinct and match its declared numeric peer.
Use `--clock` for operations with deadlines. Ordered guest requests cannot
be combined with independent slots.

Add `--read-file PATH` once per regular file, up to 32 files. Open the
file before consuming the host with `net.take_grants`. Only explicitly
granted paths can be opened. The [mixed example](../../tests/fixtures/worker-grants-file.crk)
runs a regular file read and two socket transfers with
`--workers 1 --clock --read-file payload`. A regular file read finishes
in one synchronous turn and can outlast a socket deadline.

Each slot can be claimed once across all worker instances. The supervisor
keeps the TCP sockets. POSIX uses a private control socket per slot.
Windows uses private standard streams for one nonblocking operation at a
time, releasing the shared lock between readiness probes. The session
timeout bounds the guest process on both transports.

Both emitters also run [user-defined I/O tasks](../design/threads-and-task-io.md#user-defined-io-tasks).
For a group with a user network function, reserve one lane per task,
including the caller. For example, the [three-peer exchange](../../tests/fixtures/general-io.crk)
needs two workers. Too few workers cause a build error before the group
starts. Each invocation keeps its own Wasm stack, so cancellation and
timeout can return through nested calls without replaying earlier effects.
File helpers can take their file at any argument position. The host checks
the union of rights from all reachable operations.

When a group has more tasks than execution lanes, both runners can rotate
direct spawns of `net.read_grant_suspending`, `net.write_grant_suspending`,
`net.read_exact_grant_suspending` and `net.write_all_grant_suspending`.
The group must contain at least one such transfer. The remaining spawns
may also be direct `fs.read` or `fs.read_at` calls, user file functions
or independent compute tasks. A file function finishes in one turn and
can delay the next deadline check. A compute task runs once to completion under the usual worker
effect and loan checks. Avoid waiting for a sibling inside it. A long
computation can delay the next round and its deadline checks.
The [checksum example](../../tests/fixtures/worker-grant-compute.crk)
stalls two reads and queues a write. An atomic counter checks that the
checksum runs exactly once across all rounds.

The host checks file rights and identities once before publishing work.
If the check refuses parallel execution, the caller runs the rounds alone.
The runner still
reports `no parallel group executed` if no other group used workers.
Each turn stops at completion or a wait. After joining the round, the caller pauses for
one millisecond before retrying unfinished calls with the original buffer,
progress counter and absolute deadline. Completed transfers never run again.

The [one-worker example](../../tests/fixtures/worker-grant-rounds.crk)
lets a queued write progress between two stalled reads. Other independent
grant groups still need a separate lane per task, including the caller.

### Guest TCP requests

Both runners support `net.dial` and `net.accept_once` with an exact launcher
grant. For two to eight connections in order, use [the worker batch
example](../../tools/connected_stream/README.md#node-wasm-workers). One
`net.batch` claim covers all the grants. Batch control and transfers run on
the caller with one open socket at a time. The host rejects a wrong peer,
an exhausted grant list or a second setup before disconnect.

## Direct Wasm stack and task limits

For example, run nine tasks with one worker and the caller. The worker
takes task nine and the caller takes task one. Either can claim tasks two
through eight as it becomes available. A trap closes the queue to new claims
and fails the invocation.

```sh
./crank run-wasm-workers tools/checks/wasm_thread_probe/spawn_nine.crk --wasm-backend direct --workers 1
```

Direct Wasm supports guarded recursion. Try the
[recursive example](../../tools/checks/wasm_thread_probe/spawn_recursive.crk)
with two workers. It passes records by value, handles a typed error and
checks a cancellation token captured at spawn. The expected result is
zero over 32 submissions. A cancellation token does not interrupt an
already running task.

```sh
./crank run-wasm-workers tools/checks/wasm_thread_probe/spawn_recursive.crk --wasm-backend direct --workers 2
```

The runner imports fresh, fixed shared memory. It reserves one 64 KiB
page for the caller and one per possible worker, limited by the widest
eligible group and `--workers`. The caller initializes the module once.
Workers start on demand and claim separate pages. Each stack has 64,512
bytes after the reserved header. The compiler rejects oversized or
over-aligned frames. Exhausting the stack at run time traps the invocation.

Direct rejects host capability arguments to tasks and programs requiring
shared static data or a heap. Worker startup, each group join and shutdown
have five-second limits within the Node deadline. The runner checks each
worker's final report and waits for all worker exits before returning a
result. A failed invocation never retries on another backend. The
[pool protocol](../../tools/checks/wasm_thread_probe/direct-pool.md) describes
frame lifetime, ticket ownership and failure tests.

This command is for trusted inputs. It provides no sandbox and does not
expose a browser or WASI worker interface.

## Cancellable file and stream operations

Pass a `task.Cancel` to `fs.read_cancellable`, `fs.read_at_cancellable`,
`fs.write_cancellable`, `io.read_cancellable`, or
`io.write_stream_cancellable`. The usual file and stream rights still
apply. The functions return `fs.TransferError` or `io.TransferError`
respectively, which include `task.Error`.

Each call checks the captured token before starting I/O. Both Node worker
backends also honor a live monotonic deadline while waiting for a granted
pipe on Linux or macOS, or on an inherited Windows byte pipe. The Windows
input pipe must have a single reader. Windows output pipes must allow the
launcher to query and set the pipe mode. The launcher temporarily changes
inherited stream modes on macOS and for Windows output pipes. Give the
invocation exclusive use of those stream ends until it exits and the
launcher restores their modes.
The wait returns `DeadlineExceeded` to the guest and the invocation can
continue. For regular files, the host checks the token before
starting a transfer and between write attempts. A synchronous host call that
is already in progress may finish. If the deadline passes during that call,
a completed read keeps its byte count (including zero at EOF), a completed
write succeeds and an I/O error keeps its cause. An accepted write prefix
remains written if the deadline prevents another attempt.

A token captured before scope cancellation keeps its captured state. A live
monotonic deadline advances independently. Outside the Node worker command,
these functions check the token before dispatching ordinary host I/O.
