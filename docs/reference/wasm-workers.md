# Experimental Wasm workers

Use `crank run-wasm-workers` to run a trusted, compute-only Crank program
once on Clang Wasm with up to eight Node workers. Ordinary `crank run` and
`crank build` keep their existing defaults. Wasm I/O stays sequential.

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

With Clang targeting wasm32, `wasm-ld` and Node with shared Wasm memory
and worker threads on your PATH, run the following command.

```sh
./crank run-wasm-workers sum.crk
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

Run a shared counter and a single-winner claim across eight groups with

```sh
./crank run-wasm-workers tools/checks/wasm_thread_probe/spawn_atomic.crk --workers 3
```

Four tasks per group increment the same counter and try to claim a second
cell. The program returns zero after checking all 320,000 increments and
one winner per group. Which task wins can vary. Avoid waiting for another
task to run, since the caller can execute several tasks in sequence.

## Passing records between tasks

Move a local record into a spawn with `move` and collect its result with
`task.join`. Each field must be an integer or boolean. Keep shared atomic
cells in separate `ref` parameters. This [message and receipt example](../../tools/checks/wasm_thread_probe/spawn_records.crk)
checks each reply and assigns 48 distinct tickets across 16 groups.

```sh
./crank run-wasm-workers tools/checks/wasm_thread_probe/spawn_records.crk --workers 2
```

## Which programs can run

- Use `main(host: Host) -> i32` and `task.parallel(host)`. At least one
  parallel group must execute. Each group needs two or more adjacent
  pool-eligible spawns. Check the task report with `crank effects sum.crk --target wasm`.
- Use direct, nonrecursive calls with integers, booleans, fixed arrays,
  slices, plain records as above and `base:atomic` cells. The runner rejects allocation, foreign code, exports, nested task
  groups and host effects other than thread selection, including output.
  It accepts a limited set of lowered instructions and checks task counts
  against the generated C.
- Workers take tasks from the end of the group, starting with the last
  task. The caller runs the remaining tasks in source order. The group
  joins before the next submission. After
  65,535 submissions, remaining tasks run on the caller so an old ticket
  can never claim a new frame.
- Shared memory is fixed at four Wasm pages (256 KiB). The last two pages
  contain eight separate 16 KiB worker stacks. The compiler checks static
  stack usage against a 16 KiB budget per participant. Each atomic
  wait and worker shutdown has a five-second timeout. Each external tool,
  including the Node process, has a 30-second timeout.

This command is for trusted inputs. It provides no sandbox and does not
expose a browser or WASI worker interface.
