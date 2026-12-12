# Arena collections

The collection APIs accept an explicit mutable arena for fresh allocation.
Owning elements retain their own storage and allocation domains. The compiler
tracks arena dependencies through supported containment, helper calls and owner
extraction, and checks reset and destruction after scheduled cleanup.

| Module | API |
| --- | --- |
| `core.owned_list` | `new_in(T, mut a) -> mem.Error!List(T)` |
| `core.owned_list` | `with_capacity_in(T, mut a, capacity) -> mem.Error!List(T)` |
| `core.arena_text` | `from_slice(mut a, source: []u8) -> text.Error!Text` |
| `core.arena_bytebuf` | `new(mut a) -> mem.Error!ByteBuf` |
| `core.arena_bytebuf` | `with_capacity(mut a, capacity) -> mem.Error!ByteBuf` |
| `core.map` | `new_in(V, mut a, buckets) -> map.Error!Map(V)` |
| `core.map` | `add_in(V, mut a, mut map, key: []u8, value: V) -> map.Error!void` |
| `core.map` | `set_in(V, mut a, mut map, key: []u8, value: V) -> map.Error!void` |
| `core.set` | `create_in(mut a, buckets) -> map.Error!Set` |
| `core.set` | `insert_in(mut a, mut set, key: []u8) -> map.Error!bool` |

List constructors allocate their storage slab in `a`. Existing `push` grows that
slab in its original domain. `pop`, `replace` and `swap_remove` transfer the
selected value with its own provenance. A list can hold default-allocated values
and values from several arenas, and its slab can belong to another arena.
Extracting a value does not end that value's dependency on its arena.

`core.arena_text.from_slice` validates before allocating, then reserves arena
bytes and copies through the core-only `core.text.copy_valid_in`, so the source
is validated once. Map and Set slice-key inserts do the same: each key is
validated once, before the duplicate check, growth and key allocation. Text's
`into_bytes` transfers its existing Buffer rather than allocating a copy.

Map and Set allocating operations take the arena on each call. Every newly
created outer slab, bucket, key copy and rehash scratch buffer uses that call's
arena. Growing a slab already owned by the table follows the slab's original
domain. There is no requirement that the supplied arena match earlier calls.
An offered value keeps its existing domain. Map's `get` and `set` variants still
require copyable values; `add`, `update`, `take` and `remove` support owning
values. Hashing, lookup, bucket growth, exact fallback and rehash phases match
the default APIs. These allocation choices add no ordering or collision
resistance guarantee.

Each arena carve costs a 16-byte header plus payload rounded up to 16 bytes.
Zero-capacity slabs still cost a header, retain their domain and can fail.
Destroying a carve reduces its live allocation count without reclaiming bump
space. Growth consumes a fresh carve before retiring the old one; failed growth
keeps the original descriptor and bump position unchanged. Successful private
preparation before a later Map/Set error can still consume budget while preserving
logical contents. Rehash scratch consumes budget on each successful reservation.

Reset reclaims the arena only after every dependent owner and view has finished.
Dropping a collection can leave extracted owners alive, so the collection's
last use alone does not authorize reset. Arenas remain explicit local resources;
these APIs do not add implicit allocator selection or arena transfer.

`buffer`, `buffer_fill`, `buffer_reserve` and `clone` continue to create default
storage. Cloning a supported copyable rooted buffer therefore creates an
independent default allocation. `core.arena_bytebuf` provides explicit arena
constructors, implemented by `bytebuf_with_capacity_in(mut a, capacity)`.
Existing `core.bytebuf` append/reserve/clear/into_bytes operations retain the
builder's original domain. A zero-capacity arena builder still charges a header;
`into_bytes` transfers that slab even when empty. Clearing a nonempty builder
and converting it to an empty Buffer does not allocate or reclaim its original
charge. The resulting Buffer exposes capacity equal to length; later growth
uses its original domain. These separate constructors keep ordinary
`core.bytebuf` imports on the default runtime unless arena functions are used.

Header tags route live blocks during release and growth. They do not prove that
stale pointers are detected after address reuse. Native sanitizer checks do not
provide redzones between individual bump allocations.

The current lowering retains nongeneric imported functions. Adding `create_in`
and `insert_in` therefore selects the arena-capable hosted runtime for every
`core.set` import, including callers that use only default methods. Default Set
allocation policy remains unchanged; generated artifacts and native allocation
headers do not remain identical to programs without Arena support. Unused
generic List/Map `_in` functions are specialized only when called.
