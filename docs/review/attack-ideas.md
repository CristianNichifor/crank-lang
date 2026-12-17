# Attack ideas

These are the areas the internal review left open or covered only by hand. They
come from the open rows of `docs/status/safety-review.md` (branch
`docs/safety-review`, commit 05be17b3). Start here: a finding is more likely
where nothing random has run.

## `unsafe`: `Ptr`, `c.slice_from`, C imports and callbacks

Not attacked at all.

- Make a view with `c.slice_from` leave its `unsafe` block: through a record
  field, an enum payload, a closure capture, a generic function, a `catch`
  value, a labelled `break`. E371 must stop each.
- Read the `unsafe` blocks of `base:` and `core:` against rule U8 of
  [rules.md](rules.md): find safe arguments that make one read or write outside
  its storage (zero length, a length near the integer limit, overlapping
  source and destination, an empty slice at the end of a buffer).
- Keep a pointer across a call that grows or replaces its storage.
- A callback that writes a place its caller holds as `mut`, or that is called
  from another thread.
- The aliasing and provenance text is a draft. Say where it is wrong, too weak
  for the optimizer, or stronger than the backends need.

## Cleanup and ownership against a model

Partial moves, failure in the middle of construction and `Cleanup` order were
tested by hand only.

- Write a generator like `tools/review/redirected_slices.py` whose model counts
  drops: every owner exactly once, in SPEC.md order, on every path
  (`return`, `break`, `continue`, `try`, `catch`, `fail`, `defer`).
- A record or array literal whose third field fails: are the first two
  destroyed, once?
- Move one field out, then fail; move out in one branch only; move in a loop
  that runs zero times.
- An owner inside an enum payload replaced while a match arm borrows it.
- `Cleanup` bodies that read views (E715) or try to fail (E330 to E333).
- A value that must be consumed, lost through a generic function or a closure.

## Pools, slabs and ids

17 hand programs with a stale or foreign slab id were refused. Pools and random
programs are open.

- A generational id used after its slot was released and taken again.
- An id of one pool used on another of the same type.
- A view of a pool element kept across an insert that grows the pool.
- Ids stored in a record that outlives the pool; ids crossing a task border.

## Incremental compiler against a full check

The reuse of origin checks was only read, never run against a full check.

- Change one function's body so that a caller becomes unsound (a result view now
  comes from another parameter) and check again with a warm cache: the caller
  must be checked again.
- Change only a signature's origin, a field's type, or a trait impl in another
  module.
- Compare, for many edits, the diagnostics of a warm check and a cold one. Any
  difference is a finding.

## Release mode and `--no-trap`

Removed bounds and overflow checks gave findings 6 to 8. Open: random programs
in release mode and on Clang Wasm, and `--no-trap` builds.

- `tools/review/bounds_programs.py` and `sum_programs.py` run debug tests. Run
  the same programs as release builds and with `--backends wasm`.
- Index proofs that survive something they should not: a labelled `continue`, a
  deferred call, a closure that writes the index, a write through a record that
  holds it, an index changed inside the loop condition.
- Sums whose operand limit is written twice, or through a slice element.
- `--no-trap` must refuse (E720) every operation it cannot prove; find one it
  accepts that can trap.
- Facts given to Clang (`restrict`, ranges, `assume`): a program where the fact
  is false makes Clang miscompile only in release.

## Redirected `mut` slices on the backends

At 59dbcfc5, 771 random programs with a bad access were refused. Open: the
random programs at the later commit, and the accepted ones on the backends.

- `python3 tools/review/redirected_slices.py --seeds 0:5000 --run` does both.
  Extend the generator: redirect inside a closure, through a generic function,
  to a pool element, to an arena buffer that is reset.

## Smaller gaps named in the table

- `allocator_of` and arena origins: a custom native provider, and tasks with
  the one-line form, were not tested.
- Tasks: compared with a model and ThreadSanitizer, but not together with
  redirected slices or pools.
- Stack depth: finding 5 was the 64 KiB stack of Clang Wasm, which now equals Direct Wasm. Look
  for a program inside 1000 calls that ends differently on two backends.
