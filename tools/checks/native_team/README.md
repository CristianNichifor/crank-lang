# Scoped teams for native Crank exports

A POSIX C11 host can call a pure Crank library export on a bounded worker
team. The host can submit a runtime-sized batch, do independent work, join
it and reuse the workers for another batch in the same scope. The optional
[header](../../../runtime/c/crank_team.h) implements this API outside the
generated library. Ordinary Crank programs and libraries pay no team cost.

## Running the example

From the repository root on Linux with Clang and POSIX threads, compile the
[export](job.crk) and [host](example.c) in separate translation units.
Define `CRANK_TEAM_IMPLEMENTATION` before the first include in exactly one
C file. Include `crank_team.h` normally everywhere else.

```sh
d=$(mktemp -d)
./crank build tools/checks/native_team/job.crk --target native --release --library-name lib -o "$d"
printf '#define CRANK_TEAM_IMPLEMENTATION\n#include "crank_team.h"\n' > "$d/team.c"
clang -std=c11 -O2 -pthread -Iruntime/c -I"$d" "$d/team.c" tools/checks/native_team/example.c "$d/module.so" -Wl,-rpath,"$d" -o "$d/host"
"$d/host"
```

The host prints `54`, the sum of the squares of 2, 3, 4 and 5. It explicitly
joins the first pair and receives the second on return. A library error and
a cancelled slot have separate representations.

## Owner contract

All functions except `crank_team_width` return one on success and zero on
refusal. Treat team storage and ticket contents as opaque. Keep the team,
its tickets and all calls using them in the scope body on the calling thread.
The owner must supply distinct, valid output storage. Never store a team
pointer past the body, even if a later scope reuses the same address.

- `crank_team_scope(width, job, body, context, &status, &tail)` accepts one
  to eight participants including the caller. It calls `body(team, context)`
  synchronously once and stores its integer return in `status`. Setup
  failure returns zero before calling the body. The body can return early.
  On normal return, including error returns, the scope joins the final
  outstanding batch into `tail` and waits for all worker exits. The tail
  has count zero when no batch remains.
- `crank_team_width(team)` reports the actual participant count. A width
  of one, nesting inside a scope or job, or worker startup failure gives
  serial execution on the joining caller. Partial startup first retires all
  created workers. A closed team reports zero.
- `crank_team_submit(team, inputs, count, &ticket)` copies one to 64
  signed 32-bit inputs. One outstanding batch fills the team until joined,
  even after all jobs finish. Invalid sizes, saturation and generation
  exhaustion refuse the whole batch and preserve the ticket output.
- `crank_team_cancel(team, ticket)` marks every unclaimed input cancelled
  under the claim lock. Racing claims can change which prefix ran. Calls
  already claimed deliver their real results. Repeated cancellation before
  join is harmless. Cancellation cannot interrupt a blocking call.
- `crank_team_join(team, ticket, &results)` lets the caller claim pending
  jobs, waits for all calls and consumes the ticket. Foreign and consumed
  tickets grant no operation. Read `results.slots[0..results.count)` in
  input order. Check `cancelled` first, then the signed 32-bit Crank error
  code in `error`. Only on success read the signed 64-bit `value`.
- `crank_team_shutdown(team, &results)` optionally ends the team before the
  body returns. It joins any outstanding batch into `results` and releases
  workers exactly once. Subsequent owner operations fail and scope return
  delivers an empty tail. Use separate storage for `results` and `tail`.

## Limits

The job must have the [C export ABI](../../../HOST-ABI.md) of a terminating
`fn(i32) -> E!i64` function. Build the library without its own native pool.
Check purity, worker stack needs and the absence of reentry, shared mutable
state and hidden host effects. The C type cannot prove these facts. No
Crank owner or loan crosses the queue. The body context stays on the caller.
A trap retains its ordinary ABI behavior.

Use normal returns. Never jump out, cancel a pthread or unload the library
mid-call. Unexpected synchronization failures abort the host. Batch storage
is fixed. The host pays for POSIX threads, stacks and synchronization.
An ordinary Wasm instance still belongs to one thread. The separate
[Wasm runners](../wasm_thread_probe/README.md) have their own memory rules.

Run the ownership, fallback, cancellation and linked-host tests on Linux
with Clang and its sanitizers installed.

```sh
PYTHONPATH=tests python3 -m unittest test_threaded_hosts.ThreadedHosts.test_scoped_host_team_joins_cancelled_and_outstanding_exports test_threaded_hosts.ThreadedHosts.test_host_team_public_api_works_across_translation_units
```
