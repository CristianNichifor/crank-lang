# A scoped native host team

This private POSIX adapter explores long-lived workers for a host calling a
Crank library. It uses the [native C export contract](../../../HOST-ABI.md).
A host can submit a runtime-sized batch, do independent work, join it and
reuse the workers for another batch in the same scope. The compiler and
ordinary Crank builds never include this header.

Run the fixture on Linux with Clang and its sanitizers installed.

```sh
PYTHONPATH=tests python3 -m unittest test_threaded_hosts.ThreadedHosts.test_scoped_host_team_joins_cancelled_and_outstanding_exports
```

## Owner contract

- Include `team.h` in one host translation unit. Call `team_scope` with a
  width of one to eight including the caller, a pure terminating export of
  shape `fn(i32) -> E!i64`, and a synchronous host body. The body runs once
  on the calling thread. Only the body may submit, cancel or join its work.
  Open, stop and close are internal. Use normal returns, including error
  returns. Never jump out, cancel a pthread or unload the library mid-call.
- The host grants the threads. Build the library without its own native pool.
  The host must check purity, stack needs and the absence of reentry, shared
  mutable state and hidden host effects. The C type cannot prove those facts.
  No Crank pointer, owner or loan crosses the queue. The body context stays
  on the caller. A team and its tickets stay with their owner in this scope.
- `team_submit` copies one to 64 signed inputs and returns a ticket. One
  outstanding batch fills the team until joined, even if all jobs finished.
  Bad sizes, a full team or an exhausted ticket counter reject the entire
  submission. Another team's ticket or a consumed ticket grants no operation.
- `team_cancel` marks every unclaimed input cancelled under the claim lock.
  Racing claims can change which prefix ran. Calls already claimed return
  their real value or error. Repeating cancellation is harmless. No job is
  replayed. Cancellation cannot interrupt an export that blocks.
- `team_join` lets the caller claim outstanding jobs and waits for every
  claimed call before copying results in input order. Each slot contains a
  cancellation flag, a Crank error code or a value on success. A body return
  implicitly joins its last outstanding batch and delivers the results to the
  scope caller. An empty tail has count zero. The scope returns success only
  after all workers have exited. The body's status is a separate output.
- Width one, nesting from inside a job and partial worker startup failure
  all run jobs on the joining caller in input order. Partial startup first
  joins every worker it created. Setup failure before the body returns zero.
  Unexpected synchronization failures abort the host.

The example checks normal and early exits, scalar error results, saturation,
nested host work, stale tickets, startup refusal before and after creating
workers, and cancellation with one worker held at a deterministic barrier.
Worker storage and the result array have fixed capacities. The host still
pays for POSIX threads, their stacks and synchronization. Join time depends
on job completion.

This does not extend language syntax, make blocking I/O cancellable or add
a Wasm scheduler. A Wasm instance still belongs to one thread under the
ordinary ABI. The [Wasm worker experiment](../wasm_thread_probe/README.md)
uses its own shared-memory and stack rules.
