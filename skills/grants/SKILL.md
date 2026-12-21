---
name: grants
description: Diagnose a missing Crank capability, transitive effect or host grant without broadening unrelated authority.
---

# Trace authority from a call to its host

```sh
./crank effects tests/fixtures/stream-net-tasks.crk --json
python3 -m unittest discover -s tests -p 'test_stream_scratch.py'
```

1. Trace the entry point, imports and reachable call. Check the effect report
   for I/O, allocation, release, traps, foreign calls and unknown effects.
   Include deferred cleanup. The report alone does not grant access.
2. Check the package permission, the value carrying the authority and the
   selected host's explicit grant separately. A clock and a TCP connection
   are independent. A path grant does not authorize a sibling path.
3. Use a temporary directory or local test peer. Verify the smallest
   successful grant set, remove one grant and assert refusal before the
   protected operation. Check for partial output and leaked handles.
4. Record the host and engine. The scratch integration test requires Linux.
   Report a platform skip explicitly. A sequential success cannot establish
   that a worker handled the request.

See [function effects](../../docs/reference/function-effects.md) and
[worker grants](../../docs/reference/wasm-workers.md).
