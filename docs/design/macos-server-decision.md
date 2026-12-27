# S3 decision draft for a native macOS server

Status: proposal.

- Not built: the S3 macOS server adapter and its host-specific tests await owner review.

[S1 and S2](large-servers-design.md#13-what-was-built-and-what-differs)
run on Linux. On macOS the [current behavior](../reference/server.md#backends-and-systems)
remains `NoBackend` and launcher refusal. Existing macOS compiler jobs exercise that
boundary. This proposal has no measurements on macOS.

## Decisions for the owner

1. **Start S3 or defer it?** I recommend a native macOS trial behind the
   existing [server contract](../../tests/test_server.py). Keep the public
   API, launcher options and single-threaded model unchanged. Defer if the
   second host does not yet justify maintaining another runtime implementation.
2. **What counts as enough evidence?** I recommend requiring parity on a real
   macOS runner and a separate capacity run before advertising the Linux
   10,000-place limit. If host limits prevent that run, bring the measured
   ceiling back for review before adopting a lower macOS limit.
3. **How should stop wake the loop?** I recommend a dedicated nonblocking
   pipe and the existing stop flag. Budget two descriptors for the pipe.
   This keeps signal delivery separate from queue ownership. A queue-native
   wakeup would need a separate review of signal handling and shutdown races.

## Proposed mapping

Keep the deadline heap and event budget in [core/server.crk](../../core/server.crk).
Share peer naming, table validation, admission limits and stop state with the
[Linux runtime](../../runtime/c/c_server_runtime.h). Isolate queue operations,
accepted socket setup and wakeup descriptors. Keep the
[launcher](../../tools/connected_stream/_listen.py), target diagnostics and
runtime availability in agreement when enabling the trial.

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
and macOS with Clang. Enable the macOS test host only with an implementation.
Require every contract case to execute on both hosts. A skipped class cannot
establish parity. Compare observable outcomes independently of kernel event order.

| Exercise | Required result |
| --- | --- |
| Simultaneous read, write and expiry, then drop and reuse | One event for the live name. Stale events cannot act on a replacement. |
| One-entry list with multiple continuously ready peers | Every peer makes progress. Measure turns per peer. Block adoption if either filter starves a peer. |
| Full table, descriptor shortage, idle peers | No busy loop. Deadlines still fire and admission resumes after capacity returns. |
| Buffered EOF, reset, interrupted wait and repeated stop during a write | Release the slot, wake promptly and preserve the pending response on orderly stop. |

Extend the shared fixtures for missing combinations. Keep Linux-specific
`/proc`, `prlimit` and epoll probes separate. Record the commit, OS, CPU,
SDK, Clang, descriptor limits, skipped cases and job links. Run both full
macOS shards and Linux correctness. Separately repeat the Linux 5,000-client
workload on macOS, recording idle CPU, memory, fairness and stop latency.
Test the proposed capacity separately with all 10,000 places occupied.
Keep S3 experimental if fairness, resources or teardown remain unresolved.

Windows S5, multiprocessing, channels, shared mutation, TLS and changes
to `core:listener` need separate decisions.
