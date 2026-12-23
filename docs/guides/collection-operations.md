# Collection operations and shared membership

`map.contains` of `core:map` and `set.has` of `core:set` take the collection
by shared reference. This page gives the operation table for the two modules
and the edit for callers written against an older snapshot. The contracts
are in the [map](../reference/map.md) and [set](../reference/set.md) references.

## Membership while reading an entry

A membership query reads the index and the stored key bytes. It allocates
nothing, copies no value and validates nothing: an invalid UTF-8 slice is
absent. It can run while a value or key borrowed from the same collection is
in use, on an immutable binding, and through a `ref` parameter.

```crk test
import "core:map"
import "core:set"

fn known(ages: ref map.Map(i32), name: []u8) -> bool {
    return map.contains(ages, name)
}

test "membership beside a held read" {
    mut heap = system_allocator()
    mut ages = try map.new(i32, mut heap, 4)
    try map.set(mut ages, "ada", 36)
    mut seen = try set.create(mut heap, 4)
    assert(try set.insert(mut seen, "ada"))

    let stored = try map.get_key_ref(ages, "ada")
    let live = live_allocations()
    assert(map.contains(ages, "ada") and !known(ages, "kurt"))
    assert(set.has(seen, stored) and !set.has(seen, [1]u8 { 255 }))
    assert_equal(live_allocations(), live)
    assert_equal(stored.len, 3)

    // Both collections are used below, so neither was released above.
    assert(map.remove(mut ages, "ada"))
    assert(set.remove(mut seen, "ada"))
}
```

Changes keep exclusive access. A `map.remove`, `map.set` or `set.remove`
placed before the last use of `stored` is E172. In a `for mut value in m`
body an exclusive call on `m` is E715. Membership in that body is accepted,
as `map.len` and `map.get` already were.

## Operations

`m` is a `map.Map(V)`, `s` a `set.Set` and `a` an allocator. The explicit `V`
argument is omitted. A row has two entries only when both do the same thing.

| Task | `core:map` | `core:set` | Access | Notes |
| --- | --- | --- | --- | --- |
| Construct | `map.new(V, mut a, keys)` | `set.create(mut a, keys)` | allocates in `a` | Same limit and storage rule. A set is the keys of a `Map(bool)`. |
| Size | `map.len(m)` | `set.size(s)` | shared | Same result. |
| Membership | `map.contains(m, key)` | `set.has(s, key)` | shared | Same result. No allocation or validation. |
| Borrow stored key | `map.get_key_ref(m, key)` | `set.get(s, key)` | shared | `key not found` when absent. The result retains the collection. |
| Borrow stored value | `map.get(m, key)` | none | shared | `map.get` is not `set.get`: it lends the value, not the key. |
| Insert only | `map.add(mut m, key, value)` | none | exclusive | A stored key is the error `duplicate key`. The offered value is dropped. |
| Insert, reporting novelty | none | `set.insert(mut s, key)` | exclusive | `true` when new. `false` when stored, with nothing changed or allocated. |
| Insert or replace | `map.set(mut m, key, value)` | none | exclusive | An overwritten value is dropped once. A set has nothing to replace. |
| Insert or borrow | `map.get_or_add(mut m, key, value)` | none | exclusive | Lends the stored value as `mut`. An unused offered value is dropped. |
| Replace existing | `map.update(mut m, key, value)` | none | exclusive | Returns the previous value to the caller. |
| Remove and drop | `map.remove(mut m, key)` | `set.remove(mut s, key)` | exclusive | Same `bool` result. No allocation. |
| Remove and transfer | `map.take(mut m, key)`, `map.take_ordered(mut m, key)` | none | exclusive | The value moves to the caller. |
| Iterate | `for entry in m`, `for mut value in m` | none | shared, exclusive | |

Ownership: `map.add`, `map.set`, `map.get_or_add` and `map.update` take the
value by move and copy the key bytes. `set.insert` copies the key bytes.
`map.take`, `map.take_ordered` and `map.update` move a stored value out.
Every other row lends or copies nothing that owns storage.

No function was renamed. `new`/`create`, `len`/`size` and `contains`/`has`
are pairs with one meaning and two spellings; both spellings stay.
`set.insert` has no map equivalent, since `map.add` fails on a stored key and
`map.set` replaces its value.

`core:key_map` and `core:key_set` use the same names with a key policy. Their
`key_map.contains` and `key_set.has` still take the collection as `mut`.

## Migrating callers

Delete `mut` before the collection argument of each `map.contains` and
`set.has` call. Results, evaluation order and errors are unchanged.

| Before | After |
| --- | --- |
| `map.contains(mut m, key)` | `map.contains(m, key)` |
| `map.contains(i32, mut m, key)` | `map.contains(i32, m, key)` |
| `set.has(mut s, key)` | `set.has(s, key)` |

An unedited call is rejected, with the caret on `mut`:

```text
error[E111]: Parameter map does not accept an explicit mut argument
```

No spelling is accepted by both an older snapshot and this one, so edit the
calls together with the toolchain change. From a clean working tree:

```sh
git ls-files -z '*.crk' | xargs -0 perl -pi -e \
  's/(?<![\w])(map\.contains|set\.has)\(((?:[A-Za-z_][\w.]*(?:\([^()]*\))?\s*,\s*)?)mut\s+/$1($2/g'
git diff --stat
```

The pattern leaves `key_map.contains` and `key_set.has` alone, since they
still need `mut`. It covers one explicit type argument such as `Buffer(u8)`.
For `import "core:map" as table`, add `table\.contains` to the alternation.
It misses a call split across lines after `(`. Run `crank check` on each
entry file and fix what E111 still reports.

A function that took the collection as `mut` only to ask for membership can
now take it as `ref`. That edit is optional and changes its callers the same
way.
