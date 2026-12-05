# Direct Wasm slice descriptor fields

The Direct emitter caches the data pointer and length of an immutable by-value
slice parameter in two Wasm locals when a lexical loop reads that parameter's
length, indexes it, or iterates its copyable elements. The descriptor's ordinary
ABI and frame copy remain available for calls, views and returns.

Promotion requires a direct binding identity, no mutable/ref parameter, no owning
elements and no detected descriptor address-taking. Mutable/redirection-capable
parameters and uncertain cases keep the existing frame path. Direct-name indexing
still evaluates the index once and performs both bounds checks against the cached
length. Only the descriptor is cached: element loads stay in the loop. There is
no new assumption that pointee data is immutable or disjoint from other storage.
Deferred captures, nested calls and returned views retain their existing lowering
and cleanup paths.

## Emitted-code evidence

The checked `examples/config-arena-report.uni` fixture was emitted with the
`fddf64a` MemoryEmitter and the candidate MemoryEmitter. These are static Wasm
instruction counts, not dynamic executions or performance samples. Loads include
both descriptor and payload accesses; calls count emitted call sites. Frames are
unrounded per-function reservations. Selected functions:

| Function | Loads before → after | Stores | Calls | Frame bytes before → after |
| --- | ---: | ---: | ---: | ---: |
| skip_space | 6 → 4 | 0 | 4 | 16 → 16 |
| name_end | 3 → 3 | 0 | 6 | 16 → 16 |
| scan_assignment | 6 → 4 | 15 | 18 | 544 → 544 |
| copy_name | 21 → 19 | 12 | 11 | 344 → 344 |
| decode_value | 31 → 26 | 18 | 16 | 440 → 440 |
| parse | 599 → 587 | 39 | 231 | 2880 → 2880 |
| hash_bytes_unstable | 3 → 3 | 0 | 1 | 32 → 16 |

For `name_end`, the two descriptor loads move from the repeated loop to entry;
the byte load stays in the loop, so static load count is unchanged. The hash
helper additionally loses one descriptor `memory.copy`. The complete fixture
module changes from 57,737 to 57,422 bytes; all declared language functions
contain 1,740 versus 1,704 static load instructions. Helper-call counts and stores
in the selected functions remain unchanged.

The targeted tests compare four engines and the conservative Direct fallback,
including short-circuiting, exactly-once index evaluation, mutable descriptor
redirection/data writes, errors, deferred captures, fixed-region cleanup/raw views
and fresh-instance bounds traps. These establish the tested semantics, not a
runtime speedup. A quiet paired benchmark is still required: a Wasm engine may
already optimize some baseline loads.
