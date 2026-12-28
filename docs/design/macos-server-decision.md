# S3 trial for a native macOS server

Status: partly built.

- Built: the approved trial connects the [native server](../reference/server.md#backends-and-systems)
  to `kqueue` and shares the [server contract](../../tests/test_server.py) with Linux.
- Not built: a macOS capacity qualification and the separate Windows S5 adapter.

## Trial scope

The owner approved an experimental native macOS adapter. Keep the public
API, launcher options and single-threaded model of [S1 and S2](large-servers-design.md#13-what-was-built-and-what-differs).
The first question is whether applications observe the same behavior on
both systems. The [loopback results](#capacity-follow-up) cover one workload on two runners.

Use the existing stop flag and a dedicated nonblocking pipe. Budget two
descriptors for the pipe. A queue-native wakeup would need a separate
review of signal handling and shutdown races.

## Runtime design

Keep the deadline heap and event budget in [core/server.crk](../../core/server.crk).
Share peer naming, table validation, admission limits and stop state with the
[native runtime](../../runtime/c/c_server_runtime.h). Isolate queue operations,
accepted socket setup and wakeup descriptors. Keep the
[launcher](../../tools/connected_stream/_listen.py), target diagnostics and
runtime availability in agreement.

- **Interest and identity.** Use level-triggered read and write filters
  without `EV_CLEAR`. Watch the listening socket for reads only while
  accepting. Remove both peer filters when neither direction is wanted.
  Carry the full peer name, including its 47-bit turn, in the 64-bit
  `kevent64_s.udata` field. Reserve distinct door and stop tags.
  [Apple’s event definitions](https://github.com/apple-oss-distributions/xnu/blob/main/bsd/sys/event.h)
  describe the fields and flags.
- **Delivery.** Reject stale names before merging read and write records
  for a peer. Mask by current interests. Return one entry per peer within
  the caller’s remaining capacity. The Crank loop already merges readiness
  with expiry. A read-side EOF can accompany buffered data, so allow the
  application to drain it and finish its reply. Treat a partial filter
  update as a failed watch, remove surviving interests and report the
  peer as lost. Test both directions of failure.
  [Apple’s kqueue manual](https://github.com/apple-oss-distributions/xnu/blob/main/bsd/man/man2/kqueue.2)
  covers socket EOF, change errors and timeouts.
- **Time and stop.** Pass the shorter of the supplied wait and any pending
  descriptor retry as a relative timeout. Poll when zero. On interruption
  recheck stop and allow an early return. Never restart the original wait.
  Check the stop flag before and after sleeping. A full wake pipe already
  has readable data. Retain the pipe while a handler could still write.
  Stop accepting, preserve pending replies and keep the launcher's existing
  drain timeout.

## Acceptance on one revision

Run `python3 -m unittest tests.test_server.ServerContract` on native Linux
and macOS with Clang.
Require every contract case to execute on both hosts. A skipped class cannot
establish parity. Compare observable outcomes independently of kernel event order.

| Exercise | Required result |
| --- | --- |
| Simultaneous read, write and expiry, then drop and reuse | One event for the live name. Stale events cannot act on a replacement. |
| One-entry list with multiple continuously ready peers | Every peer makes progress. Measure turns per peer. Block adoption if either filter starves a peer. |
| Full table, descriptor shortage, idle peers | No busy loop. Deadlines still fire and admission resumes after capacity returns. |
| Buffered EOF, reset, interrupted wait and repeated stop during a write | Release the slot, wake promptly and preserve the pending response on orderly stop. |

Keep Linux-specific
`/proc`, `prlimit` and epoll probes separate. Record the commit, OS, CPU,
SDK, Clang, descriptor limits, skipped cases and job links. Run both full
macOS shards and Linux correctness.

## Capacity follow-up

The [paired host run](https://github.com/CristianNichifor/crank-lang/actions/runs/52198768572)
tested commit `3c82d7d4c` on 2026-12-28. The two hosts each passed all
three stages using the local lines fixture. Peak RSS covers the child
server. Stop time includes draining a pending reply and closing clients.

| Host | Occupied | Replaced | Maximum turns to progress | Peak RSS (MiB) | Stop (ms) |
| --- | ---: | ---: | ---: | ---: | ---: |
| Linux | 1,000 | 334 | 17 | 59.3 | 22.6 |
| macOS | 1,000 | 334 | 17 | 33.8 | 14.9 |
| Linux | 5,000 | 1,667 | 80 | 59.5 | 95.8 |
| macOS | 5,000 | 1,667 | 80 | 34.7 | 50.5 |
| Linux | 10,000 | 3,334 | 158 | 59.5 | 173.9 |
| macOS | 10,000 | 3,334 | 158 | 35.8 | 287.0 |

The descriptor soft limits were 65,536 on Linux and 10,240 on macOS.
No CPU time increment was observable during the two-second idle intervals
at the resolution of the host tools. Each row represents one loopback run.
The two machines differ. These results establish occupancy and progress on
the tested hosts only. Keep S3 experimental pending sustained application
workloads and repeated measurements of tail latency.

The [persistent HTTP trials](../guides/ci.md#persistent-http-service)
record per-connection progress and latency at a separate fixed load.
Their twelve open clients exercise the application, including acknowledged
writes across orderly shutdown and restart. Keep that evidence separate
from the table above. A larger table does not imply the same service
latency at higher occupancy.

Windows S5, multiprocessing, channels, shared mutation, TLS and changes
to `core:listener` need separate decisions.
