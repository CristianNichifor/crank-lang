# Drop values in core: proposed lookup contract

Status: proposal, nothing built. It extends
[borrowed-results-design.md](borrowed-results-design.md).

## Problem

Three core lookups copy the value out, so a value type that owns storage or
has a Drop impl is refused inside core (E122 at `core/map.crk`, in `get`,
`find` and `get_or_add`). `get_ref` is the only lookup such a type can use,
and it has no counterpart for "absent as a value" or "insert when absent".

Each direct repair was tried on `feat/drop-in-core` and refused by the checker:

| Attempt | Result |
| --- | --- |
| `get` returns `Error!ref V`, `get_ref` deleted | `map.get(m, k) == missing()` gives E172: a borrowed descriptor has no equality |
| same | `let v = try map.get(m, k)` then `map.len(mut m)` gives E172: the borrow is still live |
| `find` returns `option.Option(ref V)` | E130: `ref V` is not a type argument |
| `get_or_add` returns `Error!mut V` | E002: does not parse |
| `get_or_add` returns `Error!ref V` | E171 at every caller: a ref cannot come from a `mut` parameter |

Copying uses that did keep working with a ref result: arithmetic and ordering
on `try map.get(m, k)`, and `return try map.get(m, k)` of a scalar.

## Proposal 1: tag equality on `E!ref V`, then one `get`

Rule: `x == e` and `x != e`, where `x` is `E!ref V` (or `E!mut V`) and `e` is
an error value of `E` or `missing()`, compare the error tag only. The pointee
is never read and the comparison does not extend the borrow. Two borrowed
results still have no equality with each other.

Checker: in the equality rule that raises E172 for borrowed descriptors,
admit the case where one side is an error value; lower it to the existing tag
test. No layout change.

Then `get_ref` becomes `get` and the copying `get` is deleted, in `core:map`
and `core:key_map`:

```
assert(map.get(counts, "xy") == missing())
let total = try map.get(counts, "ab")      // ref u64, read as a value
```

The second break above is a real borrow and stays an error. Two changes remove
most of it: `len` and `contains` take `ref Map(V)` instead of `mut`, and a
`let` with a written copyable type copies (`let last: i32 = try map.get(m, "")`).
The second needs a decision; whether an explicit copy spelling already exists
was not checked.

## Proposal 2: a `mut` result from the single `mut` parameter

Rule: a function with exactly one `mut` parameter may return `mut V` or
`E!mut V` that projects from it. While the result is live the argument is
exclusively borrowed: no read, write, move or second call. This is the rule
view-carrying records with a mut view field already follow (E713, "exactly
one mut parameter"), applied to a single reference. A `ref V` result from a
`mut` parameter is the same with the argument frozen instead.

Checker: parse `mut T` as the success type of an error union; in the origin
pass, accept a returned projection of the one `mut` parameter and pin the
caller's argument for the result's lifetime (E171 today). `mut V` results
exist for `iter.IterMut.item`; the error-union form needs the calling
convention in all four backends.

```
export fn get_or_add(comptime V: Type, map: mut Map(V), key: []u8, value: V) -> Error!mut V

let slot = try map.get_or_add(mut slots, key, fresh)   // copy, as today
(try map.get_or_add(mut lists, key, move empty)).len   // Drop value, in place
```

`value` is moved in or dropped once. `increment` becomes
`(try map.get_or_add(mut m, key, 0)) += by` and can be deleted afterwards.

## Proposal 3: `Option(ref V)` and `Option(mut V)`

Rule: `ref V` and `mut V` are accepted as the argument of a generic enum
only. The instance is a view-carrying enum: a local, parameter or result,
never a field or a buffer element, with the origin rules of `E!ref V`. A
match arm binds the reference; `None` has no origin. `Option(mut V)` also
needs proposal 2.

Checker: admit the argument in `generic_data.check_argument` (E130 today),
mark the instance as a view enum so the stored-view checks apply, and give
`option.unwrap_or` the origin of both operands. Layout can be one nullable
pointer; that is a new representation in every backend.

## Risks

- Instruction counts: a copying caller now gets a pointer and loads through
  it. `group-by` (`get_or_add`) and `map-words` (`get`) are on the gates.
  Not measured.
- Proposal 1 breaks callers that hold a looked-up scalar across a mutation;
  seen in `tests/pass/map-dense.crk`, more are likely in `tests/test_map.py`.
- Proposal 2 widens what a `mut` call can return; every backend must agree on
  `E!mut V`, and the exclusive pin must cover later operands of the same
  expression.
- Proposal 3 is the largest: a new kind of type argument, a new layout, and
  generic code that must be checked for both a value and a reference payload.

## Recommendation

1. Build proposal 1 and merge `get`/`get_ref` into `get`.
2. Build proposal 2 and change `get_or_add` to `Error!mut V`.
3. Do not build proposal 3. Delete `map.find`: with proposal 1,
   `map.get(m, k) catch ...` and a match on the result already express
   absence, so `find` is a second form of the same concept. `Option` keeps
   holding values only.

Proposals 1 and 2 reuse rules that exist; 3 adds a type form for one function.
