# Arena collections

Every collection is made in the allocator that the caller names: an arena, a fixed
region or the system heap. There is one constructor for all of them.
Owning elements retain their own storage and allocation domains. The compiler
tracks arena dependencies through supported containment, helper calls and owner
extraction, and checks reset and destruction after scheduled cleanup.

| Module | API |
| --- | --- |
| `core.owned_list` | `new(T, mut a) -> mem.Error!List(T)` |
| `core.owned_list` | `with_capacity(T, mut a, capacity) -> mem.Error!List(T)` |
| `core.text` | `from_slice(mut a, source: []u8) -> text.Error!Text` |
| `core.byte_builder` | `new(mut a) -> mem.Error!ByteBuilder` |
| `core.byte_builder` | `with_capacity(mut a, capacity) -> mem.Error!ByteBuilder` |
| `core.map` | `new(V, mut a, keys) -> map.Error!Map(V)` |
| `core.set` | `create(mut a, keys) -> map.Error!Set` |
| `core.key_map` | `new(K, V, P, mut a, buckets) -> key_map.Error!Map(K, V, P)` |
| `core.key_set` | `create(K, P, mut a, buckets) -> key_map.Error!Set(K, P)` |

List constructors allocate their storage slab in `a`. Existing `push` grows that
slab in its original domain. `pop`, `replace` and `swap_remove` transfer the
selected value with its own provenance. A list can hold values of the system heap
and values from several arenas, and its slab can belong to another arena.
Extracting a value does not end that value's dependency on its arena.

`core.text.from_slice` validates the source once and then copies it into `a`. Map and Set inserts validate a new key once, before any
growth. Text's
`into_bytes` transfers its existing Buffer rather than allocating a copy.

A Map or Set keeps its three slabs in that arena. Inserts take no allocator: each
slab grows in its own domain, and `core.key_map` puts new buckets beside the old ones. An offered value
keeps its existing domain. See [core.map](map.md).

Each arena carve costs a 16-byte header plus payload rounded up to 16 bytes.
Zero-capacity slabs still cost a header, retain their domain and can fail.
Destroying a carve reduces its live allocation count without reclaiming bump
space. Growth consumes a fresh carve before retiring the old one; failed growth
keeps the original descriptor and bump position unchanged. Successful private
preparation before a later Map/Set error can still consume budget while preserving
logical contents.

Reset reclaims the arena only after every dependent owner and view has finished.
Dropping a collection can leave extracted owners alive, so the collection's
last use alone does not authorize reset. Arenas remain explicit local resources;
these APIs do not add implicit allocator selection or arena transfer.

`buffer`, `buffer.fill`, `buffer.reserve`, `clone` and `slab_reserve` take the arena as
their allocator too. `clone(mut heap, value)` copies a supported copyable rooted
buffer out of the arena. The `core.byte_builder` append/reserve/clear/into_bytes operations retain the
builder's original domain. A zero-capacity arena builder still charges a header;
`into_bytes` transfers that slab even when empty. Clearing a nonempty builder
and converting it to an empty Buffer does not allocate or reclaim its original
charge. The resulting Buffer exposes capacity equal to length; later growth
uses its original domain.

Header tags route live blocks during release and growth. They do not prove that
stale pointers are detected after address reuse. Native sanitizer checks do not
provide redzones between individual bump allocations.

A program that makes no arena and no other provider pays nothing for the argument:
every `Allocator` in it can only be the system heap, so release builds call the heap
directly and leave out the arena runtime and its block headers.
