# Iteration protocol

Status: design, with slice 1 implemented (branch `feat/iteration`, on static
traits). One `for item in PLACE` form walks built-in sequences and user
collections. A user collection opts in by implementing a trait; the loop is
rewritten in the checker to the cursor loop a programmer would write by hand,
so the interpreter and the three compiled backends never see an iterator.

## Goals and non-goals

- Uniform `for` over Buffer, Slab, Map, text bytes and text code points.
- No closures, no iterator objects on the heap, no hidden allocation, no
  dynamic dispatch. The only state is an explicit cursor value.
- Mutation of the collection during the loop is rejected at compile time.
- Same executed instructions as the hand-written `while` loop.
- Not a lazy adapter library: `map`/`filter` chains are out of scope until
  there is evidence they lower to the same loops.

## The trait

    trait Iter {
        type Item
        type Cursor
        fn start(self: ref Self) -> Cursor
        fn has_item(self: ref Self, cursor: Cursor) -> bool
        fn item(self: ref Self, cursor: Cursor) -> Item
        fn advance(self: ref Self, cursor: Cursor) -> Cursor
    }

`Cursor` is a plain copyable value chosen by the impl: an index for Buffer and
Slab, a slot index for Map (`advance` skips empty slots), a byte offset for
text. It holds no reference to the collection, so it owns nothing, needs no
cleanup and cannot dangle. Every method takes the collection by `ref`: the
protocol itself cannot mutate.

Four small methods instead of one `next() -> Option(Item)`: there is no
optional value to build and take apart per element, each method is a leaf the
backends already inline, and `has_item` is exactly the hand loop's condition.

`type Item` and `type Cursor` are associated types. An impl does not declare
them: it fixes each one by the type it writes in that position, and every use
of the name within one impl must be the same type (E221 otherwise). They are
names of the trait's signatures only; `T.Item` in a bounded generic function is
a later slice.

Home in the module layout: `base:iter` (freestanding, no OS, no allocator).
`core:` collections implement it in their own modules, which the orphan rule
already requires. Until the collection roots exist, a program declares or
imports the trait; the loop uses the trait named `Iter` that is in scope.

## Lowering

    for x in PLACE { BODY }

becomes, in the enclosing block,

    mut x__cursor = Iter.start(PLACE)
    while Iter.has_item(PLACE, x__cursor) {
        let x = Iter.item(PLACE, x__cursor)
        x__cursor = Iter.advance(PLACE, x__cursor)
        BODY
    }

The four calls are ordinary qualified trait calls, resolved statically to
`Iter__Type__method` like any other. Advancing before `BODY` makes `continue`
correct with no extra label, and `break` is the `while`'s own. `PLACE` is a
name or a field path, read at every step, never copied; a temporary
(`for x in make()`) is rejected (E390) because it would be evaluated per step.

## Borrow rules

- Read-only iteration (`for x in c`): `c` is borrowed `ref` for the loop.
  `Item` is returned by value, so slice 1 covers copyable items.
- Borrowed items (`Item` is a `ref` into the collection, for owning elements):
  `item` returns a scoped alias under the existing origin rules for `ref`
  returns; the alias lives for one body execution. Later slice.
- Mutable iteration (`for mut x in c`): a second trait `IterMut` whose `item`
  takes `self: mut Self` and returns a mutable alias. Rejected for now (E391).
  Built-in arrays, slices and buffers keep their existing mutable iteration.

## Invalidation safety

While `BODY` is checked, the root binding of `PLACE` is in the checker's
active-iteration set, the mechanism mutable iteration over buffers already
uses. Any mention of that root inside the body is E112: no push, no removal, no
call that receives it, no second alias. Only the item is available. This is
stricter than needed for pure reads; relaxing it to "no `mut` use" needs an
effect summary of callees and is a later slice. The check is on the root, so
`for x in grid.rows` freezes all of `grid`.

Because failure is local (`try` at the line that can fail), the four methods
are infallible: a collection whose stepping can fail exposes a `try` function
instead of implementing `Iter`.

## Cost

Deterministic executed Wasm instructions per round of a 64-item filtered count
(`benchmarks/iteration/loop_for.uni` against the same loop written by hand in
`loop_hand.uni`), from
`python3 wasm_instruction_profile.py --rounds 0 1000 --json <source>`:

| engine      | hand loop | for-in |
|-------------|-----------|--------|
| Direct Wasm | 2697      | 2697   |
| Clang Wasm  | 1354      | 1354   |

No calls remain in either engine (`call` class 0): the impl methods are leaf
functions and are inlined.

## Slices

1. Done: associated type names in trait signatures; `for` over a named place
   of a type that implements `Iter`, by-value items, generic impls, imported
   trait; E112 invalidation; E390, E391 (block E390-E399).
2. `Iter` impls for Buffer, Slab and Map in `core:`; text bytes and code
   points as two view types (`text.bytes(t)`, `text.code_points(t)`) so the
   unit is named at the loop.
3. Borrowed items for owning elements; `IterMut`.
4. `T: Iter` in generic functions with `T.Item`.
5. Read-only use of the collection inside the body.
