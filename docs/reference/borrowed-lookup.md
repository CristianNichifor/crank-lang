# Shared borrowed lookup

Implemented and integration-validated. This slice adds
single-value read-only lookup results, not slices of owning elements. The one
mutable lookup, `get_or_add`, is under "Mutable lookup" below.

## APIs

| Module | API | Success |
| --- | --- | --- |
| core.map | `get(V, map: ref Map(V), key: []u8) -> map.Error!ref V` | Stored value |
| core.map | `get_key_ref(V, map: ref Map(V), key: []u8) -> map.Error![]u8` | Stored key bytes |
| core.key_map | `get(K,V,P,map: ref Map(K,V,P),key: ref K) -> key_map.Error!ref V` | Stored value |
| core.key_map | `get_key_ref(K,V,P,map: ref Map(K,V,P),key: ref K) -> key_map.Error!ref K` | Stored key |
| core.set | `get(set: ref Set,key: []u8) -> map.Error![]u8` | Stored key bytes |
| core.key_set | `get(K,P,set: ref Set(K,P),key: ref K) -> key_map.Error!ref K` | Stored key |
| core.pool | `get(T,pool: ref Pool(T),handle: Handle) -> pool.Error!ref T` | Stored value |

Every missing lookup fails with `KeyNotFound`. Text-keyed lookups keep raw byte
equality: an invalid UTF-8 query matches no stored key and is missing. A present
empty Text is successful and distinct from absence. A copy is spelled with a
typed `let` or a value position; consuming `take`, updates and removal keep
their behavior.

## Mutable lookup

`core.map.get_or_add(V, mut m, key, value) -> map.Error!mut V` and
`core.key_map.get_or_add(K, V, P, mut m, key, value) -> key_map.Error!mut V`
return the stored value, inserting `value` first when the key is absent. A
value (and, for key_map, a key) that is not inserted is dropped once. Bound with
`let x = mut try map.get_or_add(...)`, the result is written through, also for
a `Cleanup` value. While it is live the map is lent to it: reading the map is
allowed, changing it or lending it `mut` again is E715. A plain `let` or a
value position reads it without writing.

Lookup allocates nothing and neither copies nor transfers an owning key/value.
Multiple results may coexist. The query key is borrowed only for the lookup;
the result is rooted in the stored map/set, not the query. The entire result,
including an uninspected `E!ref V`, retains its possible backing until its last
use and any deferred uses. Rehash, mutation, removal, move and backing-domain
reset are blocked while a dependent result remains live.

## Language contract

`ref T` as a result/local type is a nonowning descriptor. Existing `p: ref T`
parameter syntax still means a shared borrow of T. `return ref place` explicitly
returns access to stable storage, with no transfer or destructor registration.
Parameter-origin summaries follow helpers and substitute the original caller
roots. Local, by-value-owning, mutable-parameter and temporary-backed references
cannot escape. `try` and `catch` preserve the roots, including unions of possible
backings. Immutable `E!ref T` parameters can forward the result descriptor.

Field/index inspection and forwarding to shared parameters read the pointee;
scalar value contexts may copy scalar values. Copying a reference descriptor is
not copying its owning pointee. No owner may be moved, assigned, destroyed or
passed to a consuming parameter through a shared reference.

References and borrowed error results cannot be stored in fields, arrays,
Buffers, generic owning containers or arbitrary enum payloads. Mutable borrowed
results, nested borrowed wrappers, public reference exports and raw pointer
operations are excluded. Internal C/Wasm reference representations do not extend
the public scalar ABI. No cross-thread sharing permission is implied.

[borrowed-lookup.crk](../../examples/borrowed-lookup.crk) exercises two simultaneous
value references, a stored-key reference, a present empty value, a missing key,
zero allocation during lookup and zero live owners after cleanup.

Whole `E!ref T` values are handled with `try` or `catch`, not printed or compared
for pointer identity. Scalar reference inspection reads the scalar; it does not
expose an address. Descriptor locals are immutable, so reassignment cannot
redirect a loan in this slice.

A failure-only helper can produce/forward a `E!ref T` wrapper with no possible
backing roots. Catching it with a rooted fallback is supported. Extracting a bare
reference with `try` when analysis finds no possible successful backing is
conservatively rejected with E171, even if execution would always propagate the
error. This slice does not introduce a separate unreachable-success proof.

## Validation

The frozen implementation passed 1,146/1,146 conformance cases, compiler units,
118 native ASan/UBSan/LeakSanitizer fixtures and 608 Direct/Clang entry comparisons
across 153 supported fixtures, zero unsupported. All 28 frozen source pins
matched after the run. Twenty-five independent focused methods cover root
retention, query lifetime, wrapper forwarding, scalar detachment, mixed/fixed
allocation domains, reference layout and nonowning destruction plans. The
example also passed a separate split-native sanitizer run with stack-use-after-
return checking. No benchmark or concurrency claim is made.
