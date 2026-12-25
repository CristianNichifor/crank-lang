# Explicit key policies

`core.key_map.Map(K,V,P)` and `core.key_set.Set(K,P)` use a nominal, compile-time policy. Existing `core.map` and `core.set` retain their UTF-8 Text-key contracts.

```crk test
fn hash_id(key: u32) -> u64 { return key as u64 }
fn same_id(a: u32, b: u32) -> bool { return a == b }
keypolicy IdPolicy(u32) { hash: hash_id, equal: same_id }
```

A policy declares one non-generic hash function returning u64 and one equality
function returning bool. Their operands must all use the same mode: by value for
copyable K, or `ref K` for read-only borrowing. K must be a concrete storable
type. Owning K requires `ref` operands; copyable policies written by value remain
supported. Values may own storage; `get` requires copyable values, while `add`, `set`,
`take`, `update` and `remove` support owning values. `set` drops an overwritten
value once.

For Text keys, the module provides read-only policy adapters:

```
import "core:text"
keypolicy TextKey(text.Text) { hash: text.hash_unstable, equal: text.eq_readonly }
```

A `ref K` parameter borrows stable owner storage for the call. It cannot mutate,
move, destroy or return an owner/view from that parameter. Copyable expressions
can be materialized as untracked argument temporaries. Calls still evaluate
arguments once, left to right, and shared borrows remain active across later
operands. Internally these parameters use `const T*` in C and an address in
Wasm; a C export takes none (E325).

`new(K,V,P,buckets)` validates policy/type compatibility even for an empty table. `key_policy_check(P,K)` is a compile-time compatibility check yielding constant true. `key_hash(P,key)` and `key_equal(P,a,b)` lower to ordinary statically resolved calls, preserving left-to-right argument evaluation. No function pointer, runtime policy object or vtable is introduced. P remains part of the Map/Set nominal type; policies cannot be substituted merely because layouts match.

A policy can be exported while its hash/equality implementations stay module-private. Functions are bound through normal module resolution at declaration, not discovered by argument type or matching spelling. Concrete policy call graphs cannot perform allocation, I/O, allocator introspection or capability access. Recursion is allowed; this restriction does not prove termination or absence of traps.

The caller must supply equality that is reflexive, symmetric and transitive, with stable hashes and equal keys producing equal hashes. The compiler does not prove these mathematical laws. Floating-point keys require an explicit policy decision for NaN and signed zero. A violated policy law can make lookup inconsistent; it does not grant raw memory access.

The libraries use separate chaining and geometric bucket growth with exact-size fallback. A fixed hash can produce O(n) chains; no collision-resistance or worst-case constant-time guarantee is made. Copyable key copies are ordinary typed copies, never raw padding-based hashing.
Owning keys transfer through typed moves. Removal may change internal order; no iteration order is exposed.

`new(K, V, P, mut a, buckets)` puts the map in `a`. `add` and `set` take no allocator: new buckets, entries and the scratch space of a rehash go where the map is. Rehash failure preserves logical entries and may retain private spare capacity. OOM and duplicate/missing-key behavior follow core.map; keys do not undergo UTF-8 validation because K is not restricted to text.

## Key ownership

`add` and `set` consume an offered key. A successful insertion
moves it into the entry. A duplicate/error path destroys the offered owner once;
`set` also destroys the redundant offered key when updating an existing entry.
Set insertion follows the same rule, including duplicate insertion returning
false. These are ordinary error-cleanup guarantees; runtime traps do not unwind.

`contains`, `get`, `take`, `update` and `remove` borrow the lookup key without
consuming it. Set `contains` and `remove` do likewise. `take` destroys the stored key
and transfers its value. `remove` destroys both stored owners. `update` retains
the stored key, transfers the new value and returns the previous value. Rehash
borrows keys while planning, then moves complete entries during commit.

A key keeps its original allocation domain. `_in` methods select the provider
for fresh table/bucket/scratch storage; they do not copy offered keys into that
provider. Slab, key and value lifetime dependencies remain separate, including
mixed-provider containers. A local Arena cannot escape through a stored key,
and every Arena dependency must outlive the receiving container's cleanup.

[owning-key-policies.crk](../../examples/owning-key-policies.crk) exercises Text
keys with deliberate collisions, growth, duplicate cleanup, owning values,
update/take/removal and Set duplicates. Hash/equality helpers inspect Text's
private bytes inside core.text; the table has no permission to mutate them.

## Shared borrowed lookup

`core.key_map.get` borrows a stored V, and `get_key_ref` borrows a stored K.
`core.key_set.get` borrows the stored K. They take shared table references
and return `key_map.Error!ref` results with `key not found` on absence. Query keys can expire
after the call because the result is rooted in the stored table. No key/value
copy, allocation, or ownership transfer occurs. See
[the borrowed lookup contract](borrowed-lookup.md) for status and restrictions.
`core.key_map.get_or_add` returns `key_map.Error!mut V`, the stored value after
inserting the key and value when absent; the table stays lent to it until its
last use.
