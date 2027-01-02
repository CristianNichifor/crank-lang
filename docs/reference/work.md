# Runtime-sized batches

Use `core:work` to divide a runtime-sized range among a fixed set of
structured tasks. Each task asks for another chunk as soon as it finishes
the last one. A slow chunk need not hold up admission of other chunks.

```crk test
import "core:work"

fn squares(jobs: ref work.Batch) -> u64 {
    mut sum: u64 = 0
    while true {
        let chunk = work.claim(jobs)
        if chunk.start == chunk.end { break }
        for i in chunk.start..chunk.end { sum += (i as u64) * (i as u64) }
    }
    return sum
}

fn compute(executor: task.Executor, count: u32) -> task.Error!u64 {
    let jobs = work.batch(count, 7) catch return 0
    mut result: u64 = 0
    try task_scope group = task.scope(executor, task.Policy.join_all) {
        let first = try spawn group, squares(ref jobs)
        let second = try spawn group, squares(ref jobs)
        result = try task.join(move first) + try task.join(move second)
    }
    return result
}

test "sum the squares from zero through nine" {
    assert_equal(try compute(task.sequential(), 10), 285)
}
```

Pass `task.parallel(host)` for a native thread pool or the opt-in
[Wasm worker command](wasm-workers.md). The same code works sequentially.
A single participant may claim the entire range. Never wait for a peer
to claim a chunk or use a chunk as proof of a mutable borrow.

## Choose a grain from a participant hint

Use `work.adaptive_batch(count, participants)` when the number of inputs
varies and you have an estimate of how many participants can work on them.
Include the caller. A hint of zero means the caller alone. The hint does
not start threads or query the machine.

The experimental heuristic aims for four chunks per participant. It rounds
the quotient up and always returns at least one, even for an empty batch.
The size stays fixed as workers claim chunks. Use `work.adaptive_grain`
to get the same size for `work.result_batch`. Keep using `work.batch` to
choose an exact grain, for example when jobs have uneven costs or a
smaller chunk helps workers notice cancellation sooner.

```crk test
import "core:work"

test "divide 17 inputs among two participants" {
    assert_equal(work.adaptive_grain(17, 2), 3)
    let jobs = try work.adaptive_batch(17, 2)
    let first = work.claim(ref jobs)
    assert_equal(first.start, 0)
    assert_equal(first.end, 3)
}
```

[Native task scaling](../guides/task-scaling.md) compares this heuristic
with an explicit grain for equal work on hosted runners.

### Limit the claim size for uneven work

When neighboring inputs can be expensive, an adaptive chunk may hold all of
them and leave one worker busy after the others finish. Use
`work.bounded_batch(count, participants, maximum)` to cap the adaptive size.
The cap never raises the grain, and claims behave as they do for `work.batch`.

The maximum limits **indices per claim**. A worker can take several claims
in a row, and one expensive input still runs on one worker.

For example, consider 65,536 inputs and four participants. The first 1,024
inputs cost 256 rounds each and the rest cost one round each. With no
cancellation the batch covers 326,656 rounds.

| Grain choice | Inputs per full claim | Successful claims | Rounds in the largest claim |
| --- | ---: | ---: | ---: |
| Adaptive | 4,096 | 16 | 265,216 (81.2%) |
| Capped at 128 | 128 | 512 | 32,768 (10.0%) |
| Fixed at 64 | 64 | 1,024 | 16,384 (5.0%) |

With the cap, eight claims cover the expensive prefix. The
[claim tests](../../tests/pass/work-team-results.crk) show how a single
participant can still reserve all eight. Counting successful claims alone
cannot tell you how many compare-exchange retries occurred or how much
time a worker spent waiting. Compare several caps with your own input
order. For equal-cost inputs, larger claims can reduce scheduling overhead.

Start with adaptive scheduling when costs are spread evenly. If most
expensive inputs fit in one claim, try a maximum small enough to divide
that run across several claims. In the
[JSONL placement trial](../../benchmarks/task-jsonl/README.md#cluster-placement-results),
128 helped when all long records fell in one adaptive claim, even at
the end of the batch. Moving the same records across a claim boundary
sometimes removed the advantage.

A zero maximum returns `work.Error.ZeroGrain`, even for zero inputs.
For `work.result_batch`, pass the size from `work.bounded_grain`, which takes
the same arguments. It returns zero for a zero maximum, and the batch
constructor then reports the error.

```crk test
import "core:work"

test "cap each claim at two inputs" {
    assert_equal(work.adaptive_grain(17, 2), 3)
    assert_equal(work.bounded_grain(17, 2, 2), 2)
    assert_equal(work.bounded_grain(17, 2, 8), 3)
    let jobs = try work.bounded_batch(17, 2, 2)
    assert_equal(work.claim(ref jobs).end, 2)
}
```

### Keep a minimum grain for cheap rows

If processing a few rows costs less than claiming them, a minimum grain
can help. Combine `work.bounded_grain` with `number.max` after validating
the limits. A minimum of 64 leaves only two claims for 70 rows, even with
four participants. The last claim can still be shorter than the minimum.
Measure this tradeoff on your inputs before choosing the limits.

```crk test
import "core:number"
import "core:work"

error Config { InvalidGrain = "expected 1 <= minimum <= maximum" }

fn row_grain(count: u32, participants: u32, minimum: u32, maximum: u32) -> Config!u32 {
    if minimum == 0 or minimum > maximum { fail Config.InvalidGrain }
    return number.max(minimum, work.bounded_grain(count, participants, maximum))
}

test "choose a grain for each row count" {
    let rows = try work.batch(70, try row_grain(70, 4, 64, 128))
    assert_equal(work.claim(ref rows).end, 64)
    assert_equal(work.claim(ref rows).end, 70)
    assert_equal(try row_grain(1536, 4, 64, 128), 96)
    assert_equal(try row_grain(65536, 4, 64, 128), 128)

    let empty = try work.batch(0, try row_grain(0, 4, 64, 128))
    assert_equal(work.claim(ref empty).end, 0)
    assert_equal(row_grain(0, 4, 128, 64) catch 999, 999)
    assert_equal(row_grain(0, 4, 0, 128) catch 999, 999)
}
```

## Lifetime and cancellation

- `work.batch(count, grain)` covers `0..count` with two `u32` arguments.
  A zero count is valid. Zero grain returns `work.Error.ZeroGrain`.
  Each batch holds one atomic cursor and two scalar bounds in caller
  storage. It needs no allocator, queue entries or per-job handles.
- Borrow the same batch by reference. `work.claim(ref jobs)` returns
  a `work.Chunk` with an inclusive start and exclusive end. The final
  chunk may be shorter than the grain. An empty chunk means admission
  has ended. Claims never overlap.
- `work.cancel(ref jobs)` returns true only for the first successful
  close of a nonempty remaining range. Cancellation and claims compete
  on the same atomic word. After a successful stop all later claims
  are empty and `work.cancelled(ref jobs)` stays true. Already claimed
  chunks remain the responsibility of their workers.
- `work.claimed(ref jobs)` counts reserved indices. A worker can still
  be using them. Join the tasks before consuming the completed results.
  An early worker return does not reissue its chunk. A worker that wants
  to stop admission on failure must explicitly call `work.cancel`.
- Create a new batch for each submission. The batch cannot be copied or
  reset. A move requires an unborrowed owner. Task-scope cleanup and
  normal error propagation still apply.

For a cancellation example with nine claimants and different range
sizes, run the [worker fixture](../../tools/checks/wasm_thread_probe/spawn_batch.crk).

```sh
./crank run-wasm-workers tools/checks/wasm_thread_probe/spawn_batch.crk --workers 8
./crank run-wasm-workers tools/checks/wasm_thread_probe/spawn_batch.crk --workers 8 --wasm-backend direct
```

## Reusing a scoped team

Create a team with `work.team(executor)` and pass `work.executor(ref team)`
to the task scope. Prepare a batch with `work.batch(count, grain)` before
moving the team or lending outputs. Invalid grain leaves the team and
caller-owned storage available.

Inside the scope, bind `let pending = work.submit(move team, move plan)`.
The team has one active submission because submission moves its owner.
Workers borrow `ref pending.jobs` and take ordinary task loans on
caller-owned inputs and outputs. A new submission starts with a fresh
claim cursor. The team and pending submission stay on the caller.

Cancel admission with `work.cancel(ref pending.jobs)`. Workers finish any
chunks they already hold. Join their ordinary task handles before reading
their output or recovering the team with `work.finish(move pending)`.
The task checker rejects recovery while any worker still borrows the
submission. Use the recovered team for a new plan in the same scope.
If a submission stays pending at scope exit, the ordinary task scope
drains its workers before releasing local storage.

Use disjoint slices or other independently proven outputs. A claim
reserves work indices and the ordinary borrow checker determines which
output storage each worker can write. With `join_all`, scope exit drains
all workers and reports unhandled task failures in spawn order.

The [storage reuse example](../../tests/fixtures/work-team-reuse.crk) partitions
one array with `views.split_mut`, cancels and drains its first submission,
then swaps the halves between tasks. On both Node worker backends, keep
the split record on the caller and pass each worker its own mutable slice
of numbers or booleans. Split the storage again only after both joins.

### Ordered per-input results

When failures need to follow input order, use one caller-owned
`work.Result(E, T)` slot per input. Prepare the submission with
`work.result_batch(E, T, count, grain, mut slots)` in place of
`work.batch`. It validates the grain and exact slot count before changing
any slot, then resets each slot to `Unstarted`. The same storage can hold
the next submission after the current workers drain.

A worker writes `Completed(value)` or `Failed(reason)` to its result slot
and continues draining its admitted work. Work that never writes a terminal
result retains `Unstarted`. After joining, call
`work.first_failure(view(slots))`. It returns an optional record containing
the first failing index and its original typed reason. Successful and
unstarted inputs do not affect that selection.

See the [ordered results tests](../../tests/pass/work-team-results.crk)
for multiple failures, failed preparation without writes, and reuse of the
same slots after cancellation.

The [team fixture](../../tests/fixtures/work-team.crk) cancels and drains
one runtime-sized submission, then reuses that team for a second
submission in the same scope.
