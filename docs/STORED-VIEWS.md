# Stored views, slice 1

Status: implemented on `feat/stored-views`. Extends D2 section 4
(`docs/HANDLES-DESIGN.md` on `docs/design-handles`), which allowed only
immutable view-carrying records and left `mut` views, iterators and
subslice writes open. Unblocks `core:format` `Writer` over caller scratch,
text code-point iterators and integer formatting into `out[at..]`.

## The rule

**A stored view borrows from a parameter of the function that builds it, and
the record holding it never leaves that function except as a call argument.**

No lifetime annotations: the parameter is the lifetime. The caller keeps the
storage alive and untouched for the whole call (existing `mut` parameter
exclusivity, SPEC "Mutable parameter exclusivity"), so a view that cannot
outlive the call cannot dangle.

## Language

- A record field may be a view: `text: []u8` (read-only) or
  `out: mut []u8` (elements writable). Such a record is *view-carrying*.
  Views of owning elements, arrays of views and generic records keep E120.
- A view field is initialised from a slice parameter `p`, `p[a..b]` or
  `p[a..]`; a `mut []T` field needs a `mut []T` parameter (E714).
- A view-carrying record is not returned, not stored in another record, enum,
  array, buffer or error union (E713). It is a local (`let` or `mut`) or a
  parameter (`it: mut CodePoints` advances an iterator in place).
- A view field is fixed at construction: assigning it, rebinding the record to
  one built from other parameters, or writing elements through a read-only
  view field is rejected (E245, D2's reserved code). Scalar fields change
  freely.
- Aliasing: a view-carrying local shares the roots of the parameters it
  borrows from, so passing it and its source to one call is E112, like any
  overlapping `mut` argument.
- Mutable subslices: `mut out[a..b]` and `mut out[a..]` are `mut []T`
  arguments when `out` is mutable. `x[a..]` means `x[a..x.len]` and needs
  a side-effect-free base. Two subslices of one root in one call are E112:
  disjointness is not proven.

## Lowering and cost

A view field is the existing `(ptr, len)` slice descriptor, already laid out
in records by every backend. A mutable subslice argument is a fresh
descriptor passed by value, as `mut []T` parameters already are. Programs
without view fields or subslice arguments compile to the same code.

## Codes

E245 (D2 block): view field fixed at construction or read-only. D2's other
codes are taken by slabs, so the escape and source checks use gaps-block
entries that `feat/gaps-g1` does not use: E713 view-carrying record escapes,
E714 view field not borrowed from a parameter view. `docs/LANGUAGE-GAPS.md`
pencilled E713-E714 for run-time traps; that design must renumber.

## Later slices

Views borrowed from locals (needs origin tracking of records in
`origins.py`), returning view-carrying records with inferred origins,
disjoint-subslice proofs, generic view-carrying records.
