# Stored views, slices 1 to 7

Status: slices 1 to 3 implemented on `feat/stored-views`, slices 4 to 6 (views
in results, enum payloads and type arguments) on `feat/views-in-results`, slice 7
(views in nested records and enums) from docs/design/views-in-values-design.md. Extends D2 section 4
(`docs/design/handles-design.md` on `docs/design-handles`), which allowed only
immutable view-carrying records and left `mut` views, iterators and
subslice writes open. Unblocks `core:format` `Writer` over caller scratch,
text code-point iterators and integer formatting into `out[at..]`.

## The rule

**A stored view borrows from a named slice or array binding that outlives the
record, and that storage is not written except through the record while the
record is live. A returned record may borrow caller storage or static bytes.
A record with writable views can borrow several exclusive slice parameters.**

No lifetime annotations: the binding is the lifetime. A parameter is kept
alive and untouched by the caller for the whole call (existing `mut`
parameter exclusivity, SPEC "Mutable parameter exclusivity"). A local is
pinned by `crank_lang/semantics/origins.py` (slice 2, below).

## Language

- A record field may be a view: `text: []u8` (read-only) or
  `out: mut []u8` (elements writable). Such a record is *view-carrying*.
  Views of owning elements and arrays of views keep E120.
  A generic record may hold `items: []T` (slice 3): each instance is an
  ordinary record, so the field, origin and escape checks run per instance
  and `[]T` over an owning `T` is E120 at the instance. Inside a generic
  body `Cursor(T)` has no instance yet, so its template gives the view
  fields: `ref Cursor(T)`, `self: ref Cursor(T)` in an impl and every
  rejection below hold there as for an ordinary record, even when nothing
  calls the function. Origins (E715, and E713 for a view of a local) are
  checked in each instance.
- A view field is initialised from a slice binding `s`, `s[a..b]` or
  `s[a..]`, or from an array local through a slice, `a[0..]` (a bare array
  name is a value copy, so it is E714). A `[]u8` field also takes a string
  literal or `view(s)` of any `str`, or a slice of a constant, `TABLE[a..b]`, whose bytes are static and pin nothing. A `mut []T` field needs mutable
  storage: a `mut []T` parameter or a `mut` local (E714), and not a parameter that was set
  to read-only storage on some path (E172). No other field of the record, whether `[]T` or
  `mut []T`, may reach what a `mut []T` field can write (E172), so two fields are always
  apart. Two ranges of one slice are allowed when the bounds show it: `s[0..n]` beside
  `s[n..]`, or checked arithmetic such as `s[0..2 * n]` beside
  `s[n + n..]` (slice 3 below). Temporaries such as call results are E714.
- A view-carrying record is not stored in an array or buffer (E713), in an
  error union only as a result (slice 4, below) and in another record or an
  enum only when its views are all read-only (slices 5 and 7, below). It is
  a local (`let` or `mut`), a parameter (`it: mut CodePoints` advances an
  iterator in place), or a result (below).
- A view field is fixed at construction: assigning it, rebinding the record to
  one built from other parameters, or writing elements through a read-only
  view field is rejected (E245, D2's reserved code). Scalar fields change
  freely.
- Aliasing: a view-carrying local shares the roots of the parameters it
  borrows from, so passing it and its source to one call is E112, like any
  overlapping `mut` argument.
- Two fields of one record may be arguments of one call, one or both of them `mut`:
  `scan(mut p.tokens, p.text)`. This is safe because a record never borrows its own
  storage (slice 7). It includes a `mut []T` field, as in `put(mut w.out, w.text)`:
  no two fields of a record reach the same storage when one of them can write it.
- Mutable subslices: `mut out[a..b]` and `mut out[a..]` are `mut []T`
  arguments when `out` is mutable. `x[a..]` means `x[a..x.len]` and needs
  a side-effect-free base. Two subslices of one root in one call are E112
  unless proven disjoint (slice 3, below).

## Slice 2: local sources and returned records

- **Origins.** `crank_lang/semantics/origins.py` gives a view-carrying record the origin set of
  its view fields, like a slice local, and a call returning one the origins
  of its summarised parameters. While the record is live (liveness, not
  scope), its origins are pinned: writing or `mut`-passing them other than
  through the record itself is E715. Two live records over one root cannot
  both write it, and a read-only record sees no writes behind it.
- **Lending the record.** `take(mut b)`, `b.at += 1` and `b = other` write the local
  record `b`, not the bytes that its read-only views show. So the source, a slice taken
  from `b.data` and another record over the same source stay usable beside it, also
  when the callee replaces the views of `b`: what was read before is a copy. This holds
  if `b` is made of numbers, `bool`, `str`, read-only slices of plain elements, and
  records, enums, arrays and buffers of these. A slice of the record's own array or
  buffer, a `ref` to one of its fields, a borrowed payload and a loop over one of its
  views still refuse the lend (E172, E715). So does any other view when the record has a
  `mut []T` field, a trait view, an atomic cell, a closure or an allocator. A `mut`
  parameter is not covered: one id stands for the record and for what its views borrow.
- **Views of one field.** `let first = key(view(p.leaf), 2)` holds `p.leaf`, so
  `p.last` may be written and lent meanwhile. The summary of `key` says which
  arguments can come back; if several can, the slice holds the path of each. An
  argument that is the whole record (`key_of(p)`), an index with a call in it and a
  record made from the view hold all of `p`. Elements of one field are not told apart.
- **Taking a record apart.** A view field bound by a destructuring `let` keeps
  the record's origins, and so does a moved record. An owned or inline field
  (`Buffer(T)`, `[N]T`, a record) lives in the record: a view of it has the
  record as an origin too, so it is not returned with the borrowed views. The
  same holds for `ref found.number`, and for what a call returns from a `ref`
  argument that could lend such a field or a reference.
- **Outliving.** A record is a local declared after its sources, so it cannot
  outlive them; rebinding it to other storage is already E245.
- **Returning.** `fn skip(text: []u8, n: usize) -> Cursor` may return a
  record whose views all borrow read-only slice parameters; the result's
  origins are those arguments at the call site, as for ref- and
  slice-returning functions. A record built over a local is E713 when
  returned. For a result with a `mut []T` field, the function must have at
  least one mutable parameter and each mutable parameter must be a slice.
  Read-only fields may still borrow read-only slice parameters.
- **Several writable sources.** A call such as `pair(mut a, mut b)` checks
  exclusivity for both inputs (E112), even if the result borrows just one.
  The caller pins every possible source of the result until its last use
  (E715). If one branch returns a writer over `a` and another over `b`, both
  stay pinned. If the function uses `b` only for scratch, the caller can
  write `b` again in the next statement. Assigning a slice parameter in
  the callee changes which storage it lends. Two fields that could then
  overlap are E172. See the [writer and pair examples](../../tests/pass/stored-view-multiple-inputs.crk).

## Slice 3: disjoint subslices

One call can lend several ranges of the same named base, including
`f(mut a[0..k + 1], mut a[1 + k..])`. The same rule applies to the slice
fields of a record. For each pair where either range is mutable, the
checker must prove that one end is at most the other start.

Bounds may use integer literals, immutable integer names and the base's
own `.len`, combined with checked addition, subtraction, negation and
multiplication by a constant. The checker normalizes each expression,
then finds the least possible difference between the two endpoints over
the full ranges of the integer types. For instance, `k + 1` is at most
`k + width + 1` for unsigned `width`. A signed width could be negative.

A division is part of the proof only when it is exact. The divisor must
be literal arithmetic with a positive value, and it must divide the
constant and every coefficient of the dividend. Then `(2 * k + 4) / 2`
is `k + 2`, and `f(mut a[0..(2 * k) / 2], mut a[k..])` is accepted like
`f(mut a[0..k], mut a[k..])`. A quotient that could round is not
used: `k / 2` and `(2 * k + 1) / 2` get the whole-root loan, also where
the ranges would be apart at run time. So does a divisor that names a
binding, even one that cancels, as in `(2 * k) / (j - j + 2)`.

An `if` comparing two immutable integer names can also establish their
order for the duration of each branch. Inside `if end <= start`, a call
may borrow `mut data[0..end]` and `mut data[start..]` together. The
`else` branch knows `start < end`, so it may split at `start + 1` and
`end`. The same rule works for record fields. Direct immutable integer
copies preserve the split point. Comparisons compose through nested
guards, a true conjunction or a false disjunction. For example, with
`let mid = b`, the guard `a < mid and b < c` separates `data[0..a + 2]`
from `data[c..]`. Each side of a comparison can also be one immutable
integer plus a checked constant offset. For instance, `a + 3 <= b + 1`
establishes a gap of two. Equality works in either direction, including
the false branch of `!=`. Negation reverses the selected branch. A true
`!=` alone supplies no ordering. The checker composes up to 32 active
ordering facts. Equality of two names contributes two facts.
A new binding that shadows
either name cannot use the original comparison. See the
[guarded splits](../../tests/fixtures/guarded-subslices.crk).

All arithmetic and slice checks still run in the written order. Even
`n + 1 - n` can trap at the addition, and `(2 * n) / 2` at the product.

Mutable names, calls (including wrapping arithmetic), nonlinear products,
quotients that are not exact
and expressions beyond the affine proof limits get the ordinary whole-root
loan. Unproved overlaps remain E112 in calls and E172 in records. A split
on one named base cannot excuse access through a different binding of the
same storage. The record continues to pin its sources through its last use.

## Slice 4: views in fallible results

A function that can fail returns the same views as one that cannot:
`fn entry(line: []u8) -> Bad!Entry`, `fn word(line: []u8) -> Bad![]u8`.

**The origins of `E!V` are those of `V`. Taking the value out (`try`,
`catch value`, `catch |e|` and the short catch forms) passes them on, and a
fallback adds its own. Nothing else changes about how long a view may live.**

- `V` can be a slice, a view-carrying record or a view-carrying enum.
  Every success path and fallback follows the return rule for `V`. An error
  path borrows nothing.
- When `V` has writable slice fields, at least one parameter must be mutable
  and all mutable parameters must be slices. For example, after
  `let pending = writer(mut bytes[0..])`, `mut w = try pending` retains
  the loan of `bytes` through the last use of `w`. The caller can then
  reuse `bytes`. A helper may forward the pending result directly.
- `E!V` is a result or a `let` (the hidden binding of a `catch |e|` is one).
  While it is live it pins its origins like `V` does: E172 for a slice, E715
  for a record. It is not a `mut` local (E170), a parameter, a field, an
  element, a capture or a context field (E120, E713).
- A call given a view of a temporary returns a view of a temporary, which no
  binding may hold (E171), also where the union has not been taken apart yet.
- A view that a call reads out of a temporary record, enum or result ends with
  the statement too. Until then it borrows all that the temporary could show:
  `show(rest(cursor(view(d.text))), grow(mut d))` is E172, and so is a loop over
  `rest(cursor(view(d.text)))` whose body changes `d`. No task gets it (E304).
  The same holds through a reference field, as in `text(Run { doc: ref d })`;
  for `ref book.front` made by a call it borrows that field only.
- A `mut` record local is rebound only to a record over the origins it was
  built with (E245). `crank_lang/semantics/origins.py` compares origin sets, so a shadowed name, a
  `try`, a fallback or a generic `mut T` parameter cannot hide another source.
- The result of a spawned task has no known origin, so a view in it cannot be
  bound after `task.join` (E171).

## Slice 5: views in enum payloads

`enum Next { Line([]u8), Pair { left: []u8, right: []u8 }, Full(Entry), End }`
may hold a read-only view, or a value whose views are all read-only.

**The origins of an enum value are those of the payload it was built with; a
variant without a view borrows nothing. A match arm hands them on to the names
it binds.** The rules of view-carrying records then apply to the enum:

- It is a local, a parameter, a result, the value of an error union, a field or
  a payload (slice 7). It is not an element, a context field or a capture (E713).
- While it is live, and while a view an arm bound is live, the storage is
  pinned (E715, E172). An arm may return its view when a record could (E171).
- A payload is written as a slice, `Next.Line(a[0..])`: an array or a buffer
  there would be a value (E714). A string literal and the view of a `str` are static.
- A `mut` local is rebound only over the origins it was built with, to static
  bytes or to a variant without a view (E245). `mut found = Next.End` followed
  by a variant with a view is therefore E245: it has no origin to keep.
- An enum with a view payload owns nothing in any variant (E713). An inline
  payload (`Code([2]u8)`) lives in the enum, so a view of it is not returned.

A read-only view record or enum parameter passed by value hands its views back
like a `[]T` parameter does when everything in it is a view or a number: no
other part of it could be borrowed instead.

## Slice 6: views as type arguments

`Option([]u8)`, `Option(Entry)` and every other generic record, enum or
function take `[]T` or a view-carrying type as a type argument, written or
inferred. **An instance is ordinary code: the checker and `crank_lang/semantics/origins.py` run over
the concrete copy, so the rules above need no generic counterpart.** A generic
body that nothing calls has no copy: there the checker substitutes the arguments
into the template, which settles what may hold a view (E713), what is a `ref`
parameter and what a view field may do (E245). Origins are checked per copy.

- A copy that would put the view in an array (E120) or a buffer (E122) is rejected.
  A `mut` local of type `T` may hold it and be set again, as `mut rest: []u8` may.
- `ref T` with `T = []u8` is E172: pass the view itself.
- `core:option` works over views as it is. The result of `unwrap_or` borrows
  from both the option and the fallback.

## Slice 7: views in nested values

`type Parser { cursor: Cursor, last: Token }`: a field or a payload may be any
record or enum whose views are all read-only, at any depth.

**A value holds a view if any field or payload does, however deep. Its origins are
the union of the origins of the parts it was built from, and the rules above apply
to the whole.** A part that is read, matched, destructured or copied out has the
origins of the whole, so a value over two texts pins both.

- `advance(mut p.cursor)` works as on a local.
- `p.last = value` writes `p`, not the storage it borrows. The value may borrow
  only what `p` was built over, or static bytes (E245).
- If `p` is a `mut` parameter, the value must be static (E245). One id stands for
  the parameter's own storage and for what its views borrow, so a value that
  borrows `p` could be a view of `p`'s own inline array or buffer, and the caller
  would not see it. A value that borrows any `mut` parameter is refused the same way.
- The value never borrows its own storage: not its inline arrays, not the buffers of
  its parts, also not through an alias (E245). `p.part.entry = p.part.other` copies
  a view and is judged by what `p` was built over.
- A value whose `Cleanup` can read a view uses it until it is destroyed, on every path:
  after the whole statement of its block that uses it last, at `return`, `break`,
  `continue` and a failing `try`, and after the deferred calls of its block. A write
  or a move of the storage before that is E715. A temporary with such a `Cleanup` pins
  its sources to the end of its statement (E172), a `while` condition's to the end
  of the condition. One that waits in a call, an operator or a literal pins them while
  the later parts run: if their `try` fails, the deferred calls run before its `Cleanup`
  (E172). In the handler of `let x = f(..) catch |e| { .. }` there is no `x`, so its
  sources are free.
- An alias, `let part = mut p.part`, keeps `p` itself alive until the last use of
  the alias, beside what the views of `p` borrow.
- Replacing a field whose type has `Cleanup` runs the old value's `Cleanup`, so its
  sources are still pinned there (E715).
- A nested record with a `mut []T` field is E713: a copy of it would be a second
  writer. So is a view-carrying value in a context, a closure environment, an array
  or a `Buffer` (E713, E122), also in a generic type that nothing uses.

## Reference fields

A record can hold shared references, as in
`type Run { machine: ref Machine, options: ref Options }`. The same rules apply
to each instance of a generic record (slices 0 to 3 of
[references in records](../design/references-in-records-design.md)).

**A reference field borrows the place it names, as a whole, for as long as the record
is live. The record is view-carrying, and every rule on this page holds for it.**

- The field type is `ref T` for a storable `T` that holds no view and no reference
  (E172): nest that record by value instead. There is no `mut ref T`, no `[N]ref T`,
  no reference in an enum payload, an error, a context or an
  `extern "C"` type (E172, E310, E213).
- The field is filled with `ref place`: a local, a parameter, a field path or an
  element, as in `Pick { item: ref list[0] }`. A bare name is E714 and its help shows
  the form, `Write item: ref o.` A temporary or a constant is no place (E714): bind it
  to a local first. A call that builds the record cannot take a temporary either (E122, E171).
  The index in `ref list[at()]` runs once, in the written order of the fields, and is checked there.
- The field is fixed (E245). The whole record is set again only to borrow what it
  borrowed before; through a `mut` parameter not at all, and never to refer to a part of
  itself: `s = State { box: .., r: ref s.box }`, `s.r = ref s.box` and
  `s = make(s.count)` are E245.
- While the record is live, and while anything read, copied or matched out of it is
  live, the places it names are not written, moved, replaced or lent `mut` (E715, E172,
  E112). `ref build.plan` borrows all of `build`. A record whose `Cleanup` reads a
  reference is live until it is destroyed. So an owner gets no other value
  (`p = try pack(2)`), loses no field (`let items = move p.items`) and is taken by no
  deferred call that runs before the last use of the record (`defer end(move p)`), and a
  slab is neither cleared nor pushed to. The statement of the last use counts too: `p = try pack(size(keep))`
  is E715; read `size(keep)` into a local first.
- It is returned only when it borrows `ref` and read-only slice parameters (E713). A
  record passed by value is not handed back. Two tasks may read through one record; the
  spawner does not write what it refers to before the join (E172), and a joined task
  gives no such record back (E171). A host token with a position, such as `host.Stream`,
  belongs to one task at a time. Two references or views of one record may show the same
  token, so no second task uses another field that reaches one (E172), also when the two
  fields show different tokens: bind two records then.
- A call whose result holds a reference borrows every `ref` argument, also a number or
  a `bool`: `fn count(n: ref u64) -> Count` takes `n` by address. Numbers, bools, and
  records, enums and arrays of them that are passed by value lend nothing.
- Reading goes through the field: `run.machine.id`, `run.machine.names[0..]`,
  `let k = run.machine`, a pattern. Nothing is written, moved or lent `mut` through it
  (E110, E122, E103).
- The record is a local, a parameter, a result, the value of an error union or a field of
  another record. It is no enum payload and no type argument, written
  or inferred, also not through a record that holds it, an alias or a distinct type
  (E172): that would be an optional reference, which is not part of the language. It is
  no element, no capture of a closure that escapes and no trait view (E713, E122, E228),
  and it has no C form (E325).
- A reference has no identity. The record is not printed (E193). `==` needs an `Equal`
  impl written by hand, which compares what the references refer to (E223). `from fields`
  is refused for `Equal`, `Hash`, `Ordered` and `Describe` when the record reaches a
  reference at any depth (E237); `assert_equal` and the built-in `==` on such a record
  are E172.
- `mut` before a field type that is no view was read and ignored. It is an error now
  (E172), so the spelling stays free: `out: mut []u8`, `sink: mut dyn Write` and the
  fields of a context keep their meaning.

- The fields are lent apart in one call: `emit(mut s.out, s.env)`, `swap(mut s.at, mut s.count)`.
  A reference field never points into its own record, so a write of `s.out` cannot reach what
  `s.env` shows. A place whose path starts with the other one overlaps (E112): `emit(mut s.out, s)`.

A bare name still cannot initialize a reference field. The borrow lasts
through the record’s last use even if the record is reassigned in between.
`assert_equal` refuses a record that has an `Equal` impl written by hand.

An enum behind a reference is matched in a function that takes it by `ref`: `match borrow h.e`
is E190, as for a local `let e = ref x`.

### Generic reference fields

In `type Pick(comptime T: Type) { item: ref T }`, the field borrows a
value of the chosen type. For example, `Pick(Buffer(u8))` can borrow a
buffer without copying its contents or taking ownership. The buffer
cannot grow or move while the borrow is live.

The compiler checks the declaration even if no code constructs a `Pick`.
Each concrete instance must also satisfy the field rules. A slice is a
valid type argument in many records, but `Pick([]u8)` would borrow a view
and fails with E172. A wrapper may store `pick: Pick(T)` by value.
`Option(Pick(i32))` and `Pick(ref i32)` both pass a reference through a
type argument and fail with E172.

Examples are in [`generic-reference-fields`](../../tests/pass/generic-reference-fields.crk),
[`reference-fields`](../../tests/pass/reference-fields.crk) and
[`reference-fields-owners`](../../tests/pass/reference-fields-owners.crk).
The `tests/reject` directory includes examples of invalid fields and escapes.

## Lowering and cost

A reference field is one pointer, as a `ref T` local is. A view field is the existing
`(ptr, len)` slice descriptor, already laid out in records by every backend. A mutable subslice argument is a fresh
descriptor passed by value, as `mut []T` parameters already are. Programs
without view fields or subslice arguments compile to the same code.

## Codes

E245 (D2 block): view field fixed at construction or read-only. D2's other
codes are taken by slabs, so the escape and source checks use gaps-block
entries that `feat/gaps-g1` does not use: E713 view-carrying record escapes,
E714 view field or payload not borrowed from a named slice or array binding, E715
storage written while a live view-carrying record borrows it. `docs/status/language-gaps.md`
pencilled E713-E714 for run-time traps; that design must renumber.

## Composition matrix

Examples are in [tests/pass](../../tests/pass) and the paired diagnostics
are in [tests/reject](../../tests/reject). The names below omit `.crk`.

| Composition | Accepted | Rejected |
| --- | --- | --- |
| Writable record | Disjoint slice lenders in `stored-view-multiple-inputs` | Mutation of pinned storage in `stored-view-return-mut-pinned` |
| Nested record | Read-only record fields in `nested-views` | Writable inner field in `nested-view-mut-field` |
| Enum | Read-only payloads in `view-payloads` | Writable record payload in `view-payload-mut-field` |
| Option | Slices and read-only records in `option-views` | Writing the original storage after extraction in `view-option-record-write` |
| Typed result | Read-only views in `view-results` and writable records in `fallible-writers` | Pending loan, owner move, second loan and local escape in `view-result-mut-stale`, `view-result-mut-move`, `view-result-mut-reborrow` and `view-result-mut-local` |
| Reference field | Calls, results, nesting, elements, a writer, `Cleanup` and tasks in `reference-fields`; owners replaced, taken apart and deferred in `reference-fields-owners` | One form each in `ref-field-*` and `mut-field-*` |
| Collections | Borrowing a buffer range in `fallible-writers` and static rows in `constant-table-views` | Storing borrowed descriptors in ordinary arrays or buffers in `generic-view-in-array` and `generic-view-in-buffer` |

A pending result cannot itself be a field or mutable binding. A successful
write through one result does not permit a second overlapping argument
(`view-result-mut-alias`). The compiler pins even a fallback lender that
only some paths reach (`view-result-mut-fallback`).

## Later slices

Views of views. A `mut []T` field in an enum, a `mut` local whose origins grow (`mut found = None`, then
`Some(view)`), an enum with both views and owners, view-carrying elements of
arrays and buffers, and a view from a joined task
(docs/design/views-in-values-design.md).
