---
name: ownership
description: Trace a Crank move, arena lifetime or overlapping loan and repair the source while preserving affine ownership.
---

# Trace ownership

From the repository root, run this negative control. The first command must
fail with E172 and the second must return an explanation.

```sh
./crank check tests/reject/views-split-mut-local-whole.crk --json
./crank --explain E172 --json
```

For repeated repairs, keep `./crank check FILE --json --watch` running and read
one line after each save.

1. Record the source range, root binding, borrowed projection, first borrower
   and conflicting operation. Inspect deferred uses and outstanding task handles.
2. In the control, the first task holds one half and the second asks for the
   entire record. In user code, join before reborrowing the whole record, or
   lend disjoint halves when the operations are genuinely independent.
3. For an arena-backed view, locate the owner of the storage. Keep it alive
   through the last consumer. For an escaping result, have the caller provide
   storage of sufficient lifetime. Check error exits and consume every owner.
4. Keep rejection fixtures negative. Add a separate passing case. Check,
   format and test the changed program on all four backends using AGENTS.md.
   Report the ownership change and any loss of parallelism.

See [stored views](../../docs/reference/stored-views.md) and
[cleanup](../../docs/reference/agent-quick-reference.md#cleanup-defer-cleanup-mustconsume).
