# Experimental Direct Wasm compute pool

Use Node with worker threads and shared Wasm memory. From the repository root
run one trusted Crank program with one to eight workers in addition to the
caller. Select Direct explicitly on the
[worker command](../../../docs/reference/wasm-workers.md). Clang remains
the default. Ordinary Direct Wasm builds stay single-threaded. The
`direct_pool.py` test helper uses the same compiler and Node runtime.

```sh
./crank run-wasm-workers --wasm-backend direct tools/checks/wasm_thread_probe/spawn_nine.crk --workers 8
./crank run-wasm-workers --wasm-backend direct tools/checks/wasm_thread_probe/spawn_recursive.crk --workers 2
```

A successful run prints the signed i32 result, parallel group count and
the first worker's thread ID. Limits above one also include the IDs of all
workers that executed tasks. Each invocation compiles and executes
one module once. The default 30-second deadline covers the entire Node
process, including synchronous guest calls and worker startup and shutdown.
Use `--timeout-ms` to set a shorter deadline. Compilation is outside it.

## Admission

Use `main(host: Host) -> i32` and `task.parallel(host)`. The compiler checks
the lowered call graph and task report. Each batch needs at least two
adjacent pool-eligible spawns. Nested worker submissions, external calls,
host effects beyond executor selection, host capabilities passed to workers,
allocation and active data are rejected before dispatch. The pool supports
direct integer, floating-point and boolean computation, flat records of those fields,
arrays, slices, typed returns
and calls through recursive functions. The compiler checks every generated
group width against the task report.

A shared `ref atomic.AtomicCell(T)` supports 32-bit and 64-bit integer load,
store, swap, wrapping addition and compare-exchange. The frontend checks
the requested memory order. The guest uses sequentially consistent Wasm
atomics for both relaxed and sequentially consistent operations. A cell
constructor initializes fresh storage. No pool invocation installs an
allocator, shares a heap or requires a lock for allocation.

[spawn_recursive.crk](spawn_recursive.crk) joins nine tasks per group,
checks values kept live across recursive calls, catches a typed error
and repeats with an explicitly cancelled token. The token is a snapshot
taken at spawn. This example does not asynchronously stop a running worker.

## Memory and entry points

Each invocation imports a fresh, zeroed, fixed-size shared `env.memory`.
It has one 64 KiB page for the caller and one per worker slot, up to the
smaller of the worker limit and the widest checked group minus one.
The caller claims page zero, initializes its slot count from a passive
segment and atomically publishes the page before workers claim their own
pages. The first word of each page holds its claim. Byte eight holds a
completion event counter on page zero and the thread ID on each peer page.
The first 1,024 bytes of each page are outside the stack. Each instance has its
own downward-growing, 16-byte-aligned stack with a 64,512-byte budget.
A frame too large or requiring stronger alignment fails compilation. Every
frame reservation checks the page boundary before subtraction. Every
successful call restores the stack. Only the caller can enter `uni_run`,
once. A trapped instance and its memory are discarded.

The caller evaluates arguments at each spawn, storing the target selector,
result address and ABI arguments in its own frame. By-value aggregates
use snapshots. Borrowed arguments retain their checked addresses. Each
result slot holds the complete error union, including any success payload.
The frontend's wait point runs before any following statement can read a
result, leave the block or reuse this storage.

## Group lifecycle

1. A dynamically selected sequential executor runs at each spawn. A
   parallel group calls `env.begin_group(count, stack, frames, queued)` with the
   active peer count, stack pointer, address of the frame-pointer list and
   number of surplus tasks. The list starts with one frame per worker,
   then the queued frames in source order.
   The host validates these pointers and starts any additional peers.
   Each new worker claims its stack and publishes its thread ID atomically.
   The host checks all new claims before publishing one ticket per peer.
   Worker one takes the last task, worker two the next-to-last, and so on.
   The caller always runs the first task. The import returns
   one after publication. After 65,535 groups it returns zero without
   publishing, so all remaining work runs once on the caller.
2. Each peer page has one atomic ticket at byte four. Bits 31–16 hold
   the nonzero generation, bits 15–3 hold the aligned page-zero frame
   address, and bits 2–0 encode pending, running, completed, cancelled or
   trapped. The guest checks the exact ticket in one compare-exchange
   before touching the frame. After their initial tasks, the caller and
   peers each claim one extra frame at a time by atomically adding four to
   the byte cursor at offset 12 in page zero. The previous cursor must be
   below the exclusive end at offset 16 to read a pointer. An end of zero
   skips the queue. The host sets these bounds before publishing tickets
   and reuses them only after the join. A peer publishes completion by
   compare-exchange after its final frame access and stack restoration.
3. The caller invokes `env.join_group()` and checks every active peer's
   exact generation, address and state. A peer signals the shared event
   counter on completion or trap. A trap wakes a caller waiting for any
   peer. The caller permits reuse only when every peer completed. A join
   has a five-second deadline.
4. A caller trap, worker trap, stale completion or timeout fails the
   invocation. A trapping worker moves the cursor past all queued pointers
   even if the caller is still in Wasm. Caller teardown closes the queue
   and cancels pending tickets. Already running work
   can continue until worker termination. No result or frame is reused,
   no invocation is retried and partial writes can remain. On normal
   shutdown each peer reports its thread ID, completion count and final
   ticket. The host checks these values, rejects missing or duplicate
   reports and waits for all worker exits before returning a result.
   Startup and shutdown each have a five-second limit. On failure the host
   terminates the workers and discards memory.

Run `python3 -m pytest -q tests/test_direct_wasm_worker_pool.py` for
differential checks and controlled lifecycle failures. Clang's experimental
runner refuses recursion. Ordinary scalar backends supply the recursive
reference. Shared static data, general allocation, over-aligned frames,
browser support and a public Direct worker ABI remain outside this runner.
