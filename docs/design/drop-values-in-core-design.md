# Cleanup values in core: proposed lookup contract

Status: partly built.

- Built: proposal 1 without tag equality (`get` returns `E!ref V`; `find` and `get_ref` are gone)
  and proposal 2 (`E!mut V` results and `get_or_add`; `increment` is gone): SPEC.md "Read-only views
  and origins" and [core.map](../reference/map.md).
- Not built: proposal 3, by decision: see [optional references](optional-references-design.md).

It extends [borrowed results](borrowed-results-design.md).

## Problem

Three core lookups copy the value out, so a value type that owns storage or
has a Cleanup impl is refused inside core (E122 at `core/map.crk`, in `get`,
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
admit the case where one side is an error value. No layout change.

This is a new operation, not an extension of one (evidence 3). Today `==`
exists only between two error unions of the same type and compares tag and
value; a union against a variant is E103 for a value union as well. The
`== missing()` idiom is that whole-union comparison against a helper that
fails. So the rule needs a typing case (`E!ref V` or `E!V` against an `E`
value, and `E!ref V` against `E!V` for the helper idiom) and a tag-only
lowering in the interpreter and each backend.

Then `get_ref` becomes `get` and the copying `get` is deleted, in `core:map`
and `core:key_map`:

```
assert(map.get(counts, "xy") == missing())
let total = try map.get(counts, "ab")      // ref u64, read as a value
```

The second break above is a real borrow and stays an error. The copy already
has a spelling (evidence 1): a `let` with a written type,
`let last: i32 = try map.get(m, "")`, and any value position (an operand, a
cast, an assignment, an argument). Only a `let` with no type keeps the
reference. No language change is needed; callers that hold the value across a
mutation write the type. `len` and `contains` should also take
`ref Map(V)` instead of `mut`.

## Proposal 2: a `mut` result from the single `mut` parameter

Rule: a function with exactly one `mut` parameter may return `mut V` or
`E!mut V` that projects from it. While the result is live the argument is
pinned as it is for a view-carrying record with a mut view field (evidence
2): writing it or passing it `mut` again is refused, reading it is allowed,
and the pin ends at the result's last use. That is weaker than an exclusive
borrow, and the note proposes the same rule, not a stricter one, so one rule
covers both. A `ref V` result from a `mut` parameter pins the same way.

Checker: parse `mut T` as the success type of an error union; in the origin
pass, accept a returned projection of the one `mut` parameter and pin the
caller's argument for the result's lifetime (E171 today). `mut V` results
exist for `iter.MutableIterable.item`; the error-union form needs the calling
convention in all four backends.

```
export fn get_or_add(comptime V: Type, map: mut Map(V), key: []u8, value: V) -> Error!mut V

let slot = try map.get_or_add(mut slots, key, fresh)   // copy, as today
(try map.get_or_add(mut lists, key, move empty)).len   // Cleanup value, in place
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
  it. For `get` no cost was found (evidence 4). `group-by` uses only
  `get_or_add`, which proposal 1 does not touch; proposal 2 is unmeasured.
- Proposal 1 is larger than first written: tag equality does not exist for
  any error union, so it is built in the checker, the interpreter and every
  backend, not admitted in one rule.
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

Proposal 2 reuses a rule that exists; 1 adds one operator case; 3 adds a type
form for one function.

If tag equality is not wanted, step 1 still stands without it: `get` returns
`E!ref V` and the few `== missing()` assertions become `contains` or a
`catch`. That is the smallest change.

## Evidence

Collected on `feat/drop-in-core` at bd3b38d8 with `./crank run`; the probes
were scratch files and are described, not kept.

1. **Copy out of a reference.** A map of `i32`, a lookup bound to `v`, then
   `map.add(mut m, ...)`, then `print(v, map.len(mut m))`:

   | Binding | Result |
   | --- | --- |
   | `let v = try map.get_ref(m, "a")` | E172, the view is live at `add` |
   | `let v: i32 = try map.get_ref(m, "a")` | runs, `5 2` |
   | `let v = (try map.get_ref(m, "a")) + 0` | runs, `5 2` |
   | `let v = (try map.get_ref(m, "a")) as i32` | runs, `5 2` |
   | `mut v: i32 = 0` then `v = try map.get_ref(m, "a")` | runs, `5 2` |
   | `let v = value(try map.get_ref(m, "a"))` | runs, `5 2` |

   The checker reads through a `ref` in a value position
   (`read_through` in `crank_lang/frontend/frontend.py`).

2. **Pin of a mut view record.** `type Win { w: mut []i32 }`,
   `fn open(s: mut []i32) -> Win`, `mut win = open(mut a[0..])`, then one
   statement before `win.w[0] = 9`:

   | Statement while `win` is live | Result |
   | --- | --- |
   | `print(a[0])` | runs, prints `1` then `9` |
   | `a[0] = 7` | E715 |
   | `mut two = open(mut a[0..])` | E715 |
   | `a[1] = 7` after the last use of `win` | runs, `9 7` |

3. **Equality of error unions.** With `fn missing() -> ME!i32` that fails
   and `fn five() -> ME!i32`:
   `missing() == missing()`, `five() == five()`, `five() == missing()` print
   `true true false`; `missing() == ME.KeyNotFound` is E103 ("Expected i32,
   found ME"). With the E172 check lifted for one borrowed side,
   `map.get_ref(m, "zz") == missing()` is E103 ("Expected Error!ref i32,
   found ME!i32") and `== ME.KeyNotFound` is E103 ("Expected ref i32, found
   ME"). The prototype stopped at the checker and was reverted; nothing ran.

4. **Instruction counts of `get` against `get_ref`.** Native,
   `./crank build --release --target native`, user-space instructions from
   `tools/icount.c`, three runs each. "After" replaces `map.get(mut m, k)`
   with `map.get_ref(m, k)` in the caller; core is unchanged.

   | Program | Before | After |
   | --- | --- | --- |
   | `examples/map-words.crk`, 3 of 4 lookups changed | 318819 to 318821 | 318820 to 318821 |
   | loop of 2,000,000 `i64` lookups over 64 keys, summed | 234889297 to 234889330 | 234889329 to 234889350 |

   Both pairs differ by less than the run-to-run spread. `map-words` does
   24 lookups, so its count is start-up; the loop is the meaningful row.
   The fourth lookup in `map-words` is the `== missing()` assertion, left
   on `get`. `benchmarks/programs/group-by/main.crk` calls no `get`, so
   its source and count do not change under proposal 1; it was not run.
   Wasm was not measured.
