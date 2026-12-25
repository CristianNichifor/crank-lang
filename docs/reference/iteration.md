# Iteration protocol

Status: slices 1 to 5 implemented except the items listed under Slices
(branch `feat/iteration`, on static traits). One `for item in PLACE` form walks built-in sequences and user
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

    trait Iterable {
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
of the name within one impl must be the same type (E221 otherwise).

For a named, nongeneric record or enum such as `Ring`, write
`Ring.Item` or `Ring.Cursor` in a type annotation or an explicit type
argument to a generic function. Exactly one trait in scope must fix that
name through a written impl method without method-level compile-time
parameters. A missing, ambiguous or circular binding is E392. A second
trait fixing the same name is ambiguous even if the types agree. Use the
concrete type directly in that case.

The [projection example](../../tests/pass/traits-concrete-associated.crk)
also shows how to store a projected value in a field. In a client module,
select both the type and the trait with `import readings.{Source, Read}`.
The type resolves before storage, ownership and argument checking. All the
usual rules for its concrete representation apply.

A function bounded by `where T: Iterable` may loop over a `ref T` and may name
`T.Item` and `T.Cursor` in its signature and body. Inside the function they are
opaque types; each instance binds them to the types the impl for its `T`
writes (`crank_lang/ir/ir.py`, `_with_associated_types`). A name the bounds do not declare is
E392.

    fn last(comptime T: Type, c: ref T, fallback: T.Item) -> T.Item where T: Iterable {
        mut found: T.Item = fallback
        for x in c { found = x }
        return found
    }

Home in the module layout: `base:iter`, the file `base/iter.crk` (module
`base.iter`; freestanding, no OS, no allocator). `base.*` imports resolve to
the bundled `base` directory the way `core.*` does. `core:` collections
implement the trait in their own modules, which the orphan rule already
requires: `core.map` does. The loop uses the trait named `Iterable` that is in
scope, so a program may still declare its own. A module that names no such trait
may loop over an imported type too: the loop then uses the `Iterable` that the
type implements.

## Lowering

    for x in PLACE { BODY }

becomes, in the enclosing block,

    mut x__cursor = Iterable.start(PLACE)
    while Iterable.has_item(PLACE, x__cursor) {
        let x = Iterable.item(PLACE, x__cursor)
        x__cursor = Iterable.advance(PLACE, x__cursor)
        BODY
    }

The four calls are ordinary qualified trait calls, resolved statically to
`Iterable__Type__method` like any other. Advancing before `BODY` makes `continue`
correct with no extra label, and `break` is the `while`'s own. `PLACE` is a
name or a field path, read at every step, never copied; a temporary
(`for x in make()`) is rejected (E390) because it would be evaluated per step.

## Borrow rules

- Read-only iteration (`for x in c`): `c` is borrowed `ref` for the loop.
  `Item` is returned by value, so slice 1 covers copyable items.
- Borrowed items (`Item` is a `ref` into the collection, for owning elements):
  `item` returns `ref T`, a scoped alias under the existing origin rules for
  `ref` returns; the alias lives for one body execution and nothing is copied.
  `Map(V)` yields `ref Entry(V)` (`entry.key`, `entry.value`).
- Built-in buffers of plain records: `for x in buf` binds each element in
  place, as for owning elements, instead of copying it. `buf` is borrowed for
  the loop (mutating it there is E172), other fields of its root stay readable,
  and `ref x.field` keeps the buffer's origin, so a function may return it.
  Scalar elements are still copied.
- Mutable iteration (`for mut x in c`): a second trait `MutableIterable` with the same
  four methods, whose `item` takes `self: mut Self` and returns `mut Item`
  (see Mutable results). The loop lowers to
  `let x = mut MutableIterable.item(mut PLACE, c)`, `c = MutableIterable.advance(PLACE, c)`,
  then BODY. While `x` is live the body may read PLACE; writing it or lending
  it `mut` is E715. Without an `MutableIterable`
  impl in scope, `for mut` over a non-built-in type is E391. Built-in arrays,
  slices and buffers keep their existing mutable iteration.

## Mutable results

`MutableIterable.item` must hand the body a writable place in the collection. A
function may return one:

    fn at(store: mut Store, index: usize) -> mut i64 {
        return mut store.items[index]
    }

`-> mut T` and `-> E!mut T` follow one rule (SPEC, "Borrowed results"):

- Exactly one `mut` parameter backs the result, and every return is
  `return mut PLACE` rooted at it (E393). Locals, by-value parameters and
  `ref` parameters cannot back it. The body may compute anything first.
- The result is a reference. `let x = mut at(mut s, i)` writes through it;
  a plain call or `let` reads it.
- While the result is live, `s` is pinned: reading it is allowed, writing it
  or lending it `mut` again is E715. The pin ends at the result's last use.
- A result cannot be returned by a function that does not return `mut`
  (E171), and its pointee must be a storable type: a record that holds views
  is refused (E172).
- An impl method returns `mut` exactly when its trait method does (E397).

## Invalidation safety

While `BODY` is checked, the root binding of `PLACE` is frozen
(`Checker.frozen_iteration`). The body may read it, index it, pass it as `ref`
and loop over it again. Changing it is E112: an assignment through the root, a
`mut` argument, a mutable borrow or a `move`. No effect summary is needed,
because a callee can only change what it receives as `mut`, and the cursor
holds no reference that a read could disturb. The check is on the root, so
`for x in grid.rows` freezes all of `grid`.

Because failure is local (`try` at the line that can fail), the four methods
are infallible: a collection whose stepping can fail exposes a `try` function
instead of implementing `Iterable`.

## Cost

Deterministic executed Wasm instructions per round of a 64-item filtered count
(`benchmarks/iteration/loop_for.crk` against the same loop written by hand in
`loop_hand.crk`), from
`python3 tools/profiling/wasm_instruction_profile.py --rounds 0 1000 --json <source>`:

| engine      | hand loop | for-in |
|-------------|-----------|--------|
| Direct Wasm | 2697      | 2697   |
| Clang Wasm  | 1354      | 1354   |

No calls remain in either engine (`call` class 0): the impl methods are leaf
functions and are inlined.

A word count over the bytes of a 64-byte `Text` (`words_for.crk`, the built-in
loop over `text.as_bytes(t)`, against `words_hand.crk`), same command:

| engine      | hand loop | for-in |
|-------------|-----------|--------|
| Direct Wasm | 2586      | 1760   |
| Clang Wasm  | 1322      | 1322   |

Direct Wasm is cheaper for the loop than for the hand-written index, which
pays a bounds check per byte.

Native user-space instructions of a whole run with `verify(1000000)` in `main`
(`crank build --target native --release`, then
`python3 crank_lang/tooling/native_instruction_profile.py --json PROGRAM`); startup jitter is a
few tens of instructions:

| program    | hand loop   | for-in      |
|------------|-------------|-------------|
| filtered   | 625,238,163 | 625,238,197 |
| word count | 601,241,808 | 601,241,789 |

Code points of a 70-byte mixed-width `Text` (`points_for.crk` against
`points_hand.crk`), same Wasm command, `total` per round:

| engine      | hand loop | for-in |
|-------------|-----------|--------|
| Direct Wasm | 3920      | 3928   |
| Clang Wasm  | 2137      | 2100   |

Native, `verify(1000000)`, same native command: hand 1,200,242,550, for-in
1,254,242,553 (it was 2.3x before small leaves called from another module
were defined inline in the calling module's C unit: each module compiles to its
own object, so the impl methods were real calls). Clang folds the second read
of the lead byte in `advance`. Direct Wasm now does too
(`wasm_code.reuse_checked_byte_loads`): the checked load that opens the
inlined `item` block still holds the byte when the inlined `advance` block
starts, so the second length check and load become one `local.get` (5020
before, 4459 after). The per-width branch chain that `advance` repeats is
folded into the one `item` already took (`wasm_code.thread_width_chains`):
both compare the same lead byte against 128, 224 and 240 in the same order,
so each arm of the `item` chain also runs the matching arm of `advance`
and the arms nest as if/else like the hand loop's (4459 before, 3928 after;
native and Clang Wasm are unchanged, the pass is Direct Wasm only). A branch-free `advance` (a two-bit width per high nibble
of the lead byte, shifted out of one `u32`) is slower on Direct Wasm: 5356
alone, 4699 with an ASCII fast path, both before the threading. A cursor that packs the decoded point with the next offset in one `u64`
(decode once) is slower on every Wasm engine: Direct Wasm 6368 with shifts,
6752 with multiplies, 6854 even with the decoder forced inline; Clang Wasm
2787.

Mutable iteration, `(x + 7) % 97` over 64 `i32` skipping 32
(`benchmarks/iteration/mut_for.crk` against `mut_hand.crk`, which indexes
`r.data[i]`), same Wasm command, `total` per round:

| engine      | hand loop | for mut |
|-------------|-----------|---------|
| Direct Wasm | 2166.175  | 2230.675 |
| Clang Wasm  | 1217.102  | 1217.102 |

This equals the hand loop written with `let x = mut r.data[i]` (2230.675):
the cursor is advanced in place right after the alias is bound, and origins
exempts that generated `advance` read, so no `x__next` copy remains (it cost
128 `local` ops per round, 2358.675). Native, `verify(1000000)`, same
native command: hand 402,276,178, for mut 402,276,199.

## Slices

1. Done: associated type names in trait signatures; `for` over a named place
   of a type that implements `Iterable`, by-value items, generic impls, imported
   trait; E112 invalidation; E390, E391 (block E390-E399).
2. Done: `base.iter`; `Iterable` for `Map(V)` in `core.map`. Text bytes are the
   built-in loop over `text.as_bytes(t)`, which names the unit at the loop.
   Slab: `Slab(T)` shares the Buffer layout, so the built-in `for` and
   `for mut` walk it; `slab_push` inside the loop is E112.
   Text code points: `core.code_points`, `let cps = of(t)` then
   `for c in cps` (a call result is still not a place, E390). `CodePoints` is
   a view record over the text's bytes; a `ref` parameter may now hold a record
   whose views are all read-only. Invalid UTF-8 policy: `Text` is valid by
   construction, so the iterator is infallible; raw bytes fail once, with
   `try text.from_slice(bytes)` at that line. Moving the text while `cps` is
   live is E715.
   `base.iter` implements `Iterable` for `Buffer(T)` with borrowed items, so a
   buffer satisfies `T: Iterable`; the built-in loop still walks a buffer
   directly.
3. Done: borrowed items for owning elements; mutable-alias returns
   (E393-E397) and `for mut` over `MutableIterable`, generic impls included.
   `MutableIterable` lives in `base.iter`; `core.map` implements it over values
   (`for mut v in map`). A function bounded by `T: MutableIterable` may name
   `T.Item` and walk a parameter of type `T` with `for mut`. Because the
   loop expands the `item` place of the impl an instance names, such a
   function is not checked once: each concrete call copies it with its type
   arguments substituted and checks the copy, and a generic caller that
   forwards its own type parameter to it is copied the same way. A `usize`
   compile-time parameter on such a function is still E391. Importing
   `MutableIterable` alone keeps `Iterable` in scope for read-only loops. Open: the
   two extra Direct Wasm local ops per item.
4. Done: `T: Iterable` in generic functions with `T.Item` (E392).
5. Done: read-only use of the collection inside the body.
