# C handles: owning a pointer from a C library

Status: partly built.

- Built: the core of option A (#335): E214 holds in imported modules too, and a private pointer
  field is allowed in a type with `Cleanup`, SPEC.md "base:c types, pointers and callbacks".
- Not built: the guide in [c-interop.md](../reference/c-interop.md), the test with a parent, a child
  and a close that can fail, and the warning of option B.

The owner chose option A on 2026-12-25. "Problem" describes the state before #335. The programs
below were built and run on 2026-12-24 (native, with a small C library).

## What a program can write today

A record with one private pointer and a `Cleanup` impl is a typed, owned handle
of one machine word:

```crank
extern "C" type store_t;
extern "C" fn store_open(start: i32) -> NullableMutPtr(store_t);
extern "C" fn store_close(s: MutPtr(store_t));

pub type Store { private raw: MutPtr(store_t) }
impl cleanup.Cleanup for Store { fn cleanup(self: mut Self) { unsafe { store_close(self.raw) } } }
```

In another module it can be a field, a `Buffer` element or an argument, and C
closes each one once. A copy without `move` and a use after `move` are refused
(E160). So are reading `raw` and comparing two handles (E206).

## Problem

**Before #335 the rules forbade this record, and did not check it.** SPEC.md refused an
exported record with a pointer field (E214), private or not. `crank check` on the module
itself reports it. A program that imports the module was accepted. The gap also let
through what E214 is for: with a public field `raw`, safe code in the importing
program built a second `Store` from the first, and C closed one object twice.

Three traps for the author of a wrapper come on top:

1. **The parent closes too early.** Crank destroys a value after its last use. After
   `let d = try open()` and `let r = try query(d)`, nothing uses `d` any more. So C
   closed the database before `get(r)` read the row. No line of the caller is wrong.
2. **Without `Cleanup` the record is copied.** `let b = a`, then `close(a)` and
   `close(b)`, is accepted. It closed the C object twice and glibc stopped the
   program. `MustConsume` alone is E334 on a record without an owner.
3. **A close that can fail** cannot take the pointer out of the record (E332).

Traps 1 and 3 have an answer in today's language:

- The child keeps a view of its parent: `Db` gets a field `anchor: [1]u8`, the row
  gets `of: []u8`, and `query` fills it from `d.anchor[0..]`. The checker then
  keeps `d` open until the row is closed, and refuses to move `d` before (E715).
- The field is a `NullableMutPtr`. `close` takes the pointer, writes `c.null` in
  its place and reports the error. `Cleanup` does nothing for null, and still
  closes a handle that an error path left behind.

C handles exist only on the native target; the other backends refuse them (E212).

## Options

| | Option | Cost | Risk |
| --- | --- | --- | --- |
| A | E214 allows a private pointer field in a record with `Cleanup`, and holds in imported modules too. The pattern gets a guide and a tested example | a small change in one check | modules that pass today only through the gap are then refused |
| B | A, and a warning for any other record that keeps a C pointer | one more check | a record that only borrows a pointer gets the warning too |
| C | A handle type in the language, with its close function and its parent | new syntax, four backends | large, and it states what a record already can |

[The interop design](interop-design.md), section 3.4, plans wrappers of this shape for
`vendor:` packages. It mentions neither the conflict with E214 nor the parent.

## Recommendation

**A.** The pieces exist. At run time they cost one word in the parent and one slice in
the child. What is missing is a rule that agrees with the pattern, and a page that
shows an author traps 1 to 3. B can follow when wrappers exist to try it on.

What it takes: the change to E214 with reject and pass fixtures that import a module, one
sentence in SPEC.md, a section in [c-interop.md](../reference/c-interop.md), and a
native test with parent, child and a close that can fail, which checks the order of the
closes.
