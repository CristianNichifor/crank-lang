# Single-owner experiment

Run `./crank test tools/checks/single_owner/main.crk --backend all` from the repository root.
The Python checks in `tests/test_single_owner.py` compare the cleanup trace and test rejected loans.

`Single(T)` wraps a private buffer containing exactly one initialized value. The
caller chooses the allocator for the slot. The payload retains its own allocator.
Creating an owner reserves one slot and consumes the offered value even on
allocation failure. Moving a descriptor, replacing a payload or taking one out
needs no further allocation. A shared read borrows the payload until its last
use. Replacement transfers the old payload to the caller. Taking consumes the
owner and returns the payload through the checked buffer pop operation.

The tests move nested owners through a growing buffer. They check that a heap
payload survives destruction of its arena-backed slot and that an arena-backed
payload still prevents reset after extraction from a heap slot. With a 32-byte
arena, a single i32 uses the whole budget including the carve header and
rounding. Replacing and extracting it still succeed.

This private module inherits buffer element restrictions and descriptor size.
It gives no address-stability guarantee. The arena stays in the scope that
created it. Supporting a movable arena itself would require separate changes
to the language's origin and destruction rules.
