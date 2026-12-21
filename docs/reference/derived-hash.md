# Deriving a hash from fields

Declare or import a trait named `Hash` with a method that takes a shared
receiver and returns `u64`. Give the field types their own implementations.
The compiler can then generate a record or enum implementation in its
declaring module.

```crk test
trait Hash { fn hash(self: ref Self) -> u64 }
impl Hash for u64 { fn hash(self: ref Self) -> u64 { return self } }

type Point { x: u64, y: u64 }
impl Equal for Point from fields
impl Hash for Point from fields

test "equal points have the same hash" {
    let a = Point { x: 1, y: 2 }
    let b = Point { x: 1, y: 2 }
    assert(a == b)
    assert_equal(Hash.hash(a), Hash.hash(b))
}
```

The generated method borrows each field in declaration order. It starts
with `14695981039346656037` and updates the accumulator for each word
using `int.wrapping_mul(accumulator ^ word, 1099511628211)`. An enum
contributes its zero-based variant index first, then the active payload.
Named payloads contribute one hash per field. A positional payload
contributes its own hash as one word. The mix is deterministic and unkeyed.

Every field or positional payload needs `Hash` (E223). The enclosing type
needs `Equal` (E229). If a custom equality ignores a field, write a custom
hash that also ignores it. The compiler checks the presence of the impls.
The author must ensure equal values always produce equal hashes.

A generic record or enum can use
`impl(comptime T: Type) Hash for Key(T) where T: Hash from fields`.
Its bounds must cover the corresponding `Equal` implementation, including
any bounds on that implementation. The [generic enum example](../../tests/pass/traits-derived-generic-enum.crk)
compares variants by declaration order and hashes the active payload using
the chosen type argument's methods. The [record example](../../tests/pass/traits-derived-hash.crk)
also covers nested records and generic keys.
