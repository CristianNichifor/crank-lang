# Parts of one slice for several tasks

Status: partly built.

- Built: part A as a library function, `views.split_mut` (#262, SPEC.md "Views").
- Not built: part B, open and not scheduled, and part C, deferred until a program needs it.

Builds on [Concurrency](concurrency-design.md), section 2.4, and [Stored
views](../reference/stored-views.md).

Two things were refused because the compiler could not see that they are safe:
two `mut` halves of one buffer in one function (E172), and `spawn` in a loop
(E309), so the number of tasks was fixed in the source.

## A. `views.split_mut`

```
fn both(executor: task.Executor, halves: mut views.Split(i64)) -> task.Error!void {
    try task_scope tasks = task.scope(executor, task.Policy.join_all) {
        let a = try spawn tasks, sort(mut halves.left)
        let b = try spawn tasks, sort(mut halves.right)
    }
}

mut halves = views.split_mut(i64, mut values[0..], middle)
try both(executor, mut halves)
```

`split_mut` in `core/views.crk` is a plain library function with no
compiler knowledge. It returns `Split(T) { left: mut []T, right: mut []T }`,
an ordinary record with mutable views, and traps (R010) through the slice
itself unless `middle <= values.len`.

The earlier plan for A, a `pub(package)` marker trait `Disjoint` that core
puts on `Split` and a check of every literal of a marked type, is dropped. The
record rule of `7d250d4c` (`fix(views)!: keep the mut fields of a record
apart`) already gives what the marker was for:

- A record literal whose `mut` slice fields come from one slice with bounds that
  are provably apart is marked as such (`apart_fields`, in the frontend), and
  `origins.py` refuses any other overlap of two `mut` fields with E172. So the
  fields of every record value are apart, for every record type, with no marker.
- Two places that go through different fields of one record are then apart in
  the arguments of one call and in the loans of tasks
  (`tests/pass/spawn-record-fields.crk`).
- Recursion splits a part again: a task that gets one field calls `split_mut` on
  it and spawns its own tasks (`tests/pass/views-split-mut.crk`). With nested
  scopes this gives an unbounded number of tasks from a fixed number of spawns in
  the source.

What the rule does not give: the fields of a `Split` held in a local of the same
function. A loan of one field there lends the whole record, so the tasks get the
record as a parameter, as above.

Refused, each with a fixture:

| Case | Code | Fixture |
| --- | --- | --- |
| two tasks get the same part | E172 | `tests/reject/views-split-mut-same-part.crk` |
| a part and the whole slice | E172 | `tests/reject/views-split-mut-part-and-whole.crk` |
| a part while its own parts are with a task | E172 | `tests/reject/views-split-mut-lent-sub-parts.crk` |

## B. `views.chunks_mut` and `spawn` in a loop

Open, not scheduled. Recursion over halves already gives many tasks; B waits for
a program that needs a task per chunk.

```
mut pieces = views.chunks_mut(mut values[0..], size)
for mut part, mut sum in pieces, mut sums {
    spawn tasks, add(part, mut sum)
}
```

- **`spawn` as a statement** has no handle. It is allowed wherever `spawn` is, for
  a function that returns `void` or `E!void`; a result goes to a `mut` place.
  The scope waits for it at its end. Today a spawn not bound by `let` at the top
  level of the scope is refused with E309.
- **No error is lost.** The first error in the order of the spawns is the result of
  the scope, as for a handle that nobody joins. The error set of the task must be
  in the set of the scope: else the program is refused, also when the scope
  has `catch`.
- **A loop round.** A loan in a loop lasts to the end of the scope, and the body is
  checked against its own loans. So what a task gets to change must be another
  place in each round: the element of a `for mut` loop or a part of
  `chunks_mut`. Reads, copies and the `move` of a value made in the same round are
  free.
- **Disjoint items.** This needs a new proof: the `for` source must hand out
  `items[cursor..end]` and go on at `end`. The record rule does not cover it,
  because the parts are not fields of one record.
- **Arenas.** A task in a loop gets no arena from outside of the round. It may use
  the system heap.
- **Frames.** Today a frame is on the stack, and the source fixes the number. In a loop
  the caller runs batches of at most 64 tasks and waits for each batch. The stack
  has a bound, nothing can fail, and the order of results, of errors and of the first
  trap stays the same. The cost: one slow task holds up its batch.

Not built: `Buffer(Task(T))`. With a handle in a buffer, which task is joined is
known only at run time, and loans end at joins.

What B must refuse:

| Case | Code |
| --- | --- |
| the same `mut` place in each round | E172 |
| a local of the round is lent, not moved | E304 |
| a `mut` capture of a name from outside of the round | E172 |
| a source that is not known to give apart parts | E172 |
| an inner loop takes the parts of the outer one | E172 |
| the parts are used after the loop, before the end of the scope | E172 |
| an arena from outside of the round | E172 |
| a task whose error the scope does not report | E103 |
| a spawn without a handle drops a result | E309 |

## C. Two ranges at two spawns

Deferred. `mut values[0..m]` and `mut values[m..n]` at two spawns, proven with
the same bounds as in one call. It covers less than A and adds a proof that lasts
over statements, so it waits for a program that needs it.
