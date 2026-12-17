# Fixed-region arenas

`mut region = try arena_from_slice(mut backing)` borrows a direct mutable local `[N]u8` array as arena storage. Parameters, fields, aliases, temporary arrays and arbitrary slices are excluded in this slice. Despite the constructor's name, accepting a general slice is not yet supported.

The array is aligned for typed storage. The full N bytes form the budget, with the same 16-byte header and rounded payload accounting as hosted arenas. N=0 is invalid; a nonempty region smaller than one header can be constructed but cannot allocate. The region control handle contributes no heap allocation; live carved buffers do contribute to live_allocations.

The backing is exclusively borrowed until the Arena is actually destroyed. Reset retains that loan. Rooted owners and views keep the Arena and backing alive. Successful reset and destruction scrub the entire used prefix before releasing or reusing storage; the untouched tail is preserved. Reset/destruction therefore cost O(used bytes), not O(1). A failed carve leaves budget and backing unchanged.

Native C uses aligned raw stack storage with typed initialization and byte/memcpy access at the array boundary. Storage is hoisted once per marked binding per function activation, avoiding cumulative alloca growth in loops. Wasm uses an aligned frame region. The interpreter retains the backing representation and stages fallible host preparation before publishing writes.

Hosted and fixed providers share Arena allocation/growth APIs and the borrowed Allocator interface. Nested List, Text, Map, Set and ByteBuilder operations are supported when all fresh storage comes from the fixed provider. Freestanding resource analysis rejects default/hosted allocation, cloning into the default heap, unsupported imports and unknown storage sources. Both Wasm backends additionally verify no imports, no memory.grow and exactly one memory with minimum equal to maximum.

The backing storage is stack/frame storage, so its physical size contributes to stack requirements. The prototype's existing compiler limits still apply; large unrolled array literals can be expensive to compile. Fixed-region support is not a claim of hardware-target or interrupt support.
