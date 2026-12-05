# Explicit copyable-key policies

`core.key_map.Map(K,V,P)` and `core.key_set.Set(K,P)` use a nominal, compile-time policy. Existing `core.map` and `core.set` retain their UTF-8 Text-key contracts.

```
fn hash_id(key: u32) -> u64 { return key as u64 }
fn same_id(a: u32, b: u32) -> bool { return a == b }
keypolicy IdPolicy(u32) { hash: hash_id, equal: same_id }
```

A policy declares exactly one non-generic hash function taking K by value and returning u64, and one non-generic equality function taking two K values and returning bool. K must be a concrete recursively copyable storage type. Owning keys and borrowed-key lookup are not supported by this slice. Values may own storage; `get` and `set` require copyable values, while `add`, `take`, `update` and `remove` support owning values.

`new(K,V,P,buckets)` validates policy/type compatibility even for an empty table. `key_policy_check(P,K)` is a compile-time compatibility check yielding constant true. `key_hash(P,key)` and `key_equal(P,a,b)` lower to ordinary statically resolved calls, preserving left-to-right argument evaluation. No function pointer, runtime policy object or vtable is introduced. P remains part of the Map/Set nominal type; policies cannot be substituted merely because layouts match.

A policy can be exported while its hash/equality implementations stay module-private. Functions are bound through normal module resolution at declaration, not discovered by argument type or matching spelling. Concrete policy call graphs cannot perform allocation, I/O, allocator introspection or capability access. Recursion is allowed; this restriction does not prove termination or absence of traps.

The caller must supply equality that is reflexive, symmetric and transitive, with stable hashes and equal keys producing equal hashes. The compiler does not prove these mathematical laws. Floating-point keys require an explicit policy decision for NaN and signed zero. A violated policy law can make lookup inconsistent; it does not grant raw memory access.

The libraries use separate chaining and geometric bucket growth with exact-size fallback. A fixed hash can produce O(n) chains; no collision-resistance or worst-case constant-time guarantee is made. Key copies are ordinary typed copies, never raw padding-based hashing. Removal may change internal order; no iteration order is exposed.

`new_in`, `add_in` and `set_in` select an explicit allocation provider for fresh storage. Existing slabs retain their own allocation domain when grown. Rehash failure preserves logical entries and may retain private spare capacity. OOM and duplicate/missing-key behavior follow core.map; keys do not undergo UTF-8 validation because K is not restricted to text.
