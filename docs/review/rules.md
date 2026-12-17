# Rules under review

SPEC.md is the only normative text. This page says where each rule is and which
diagnostics enforce it, so that a reviewer can go from a rule to its fixtures:
`rg -l "expect: E172" tests/reject` lists the programs refused with E172.

The codes are the ones each SPEC.md section names. A code can appear under
several rules.

## Index

| Rule | SPEC.md section | Codes named there | More |
|---|---|---|---|
| Moves, `mut` and `ref` access, one writer | "Ownership" | E108 E110 E120 E122 E160 E170 E171 E172 E183 E713 E715, R004 | [operational contract](../reference/operational-contract.md) |
| Views keep their origin alive and unchanged | "Read-only views and origins" | E103 E110 E122 E170 E171 E172 E393 E397 E713 | [stored views](../reference/stored-views.md), [borrowed access](../reference/borrowed-access-contract.md) |
| Views of bytes | "String bytes", "Views (`core:views`)" | E170 E171 E390 E714 E715, R010 | |
| Order of evaluation, `defer`, cleanup | "Evaluation and cleanup" | E172 E715 | |
| Destruction order | "Destruction order" (under "Evaluation and cleanup") | E172 E715 | |
| Values that must be consumed | "Values that must be consumed" | E160 E331 E334 | |
| `Cleanup` cannot fail | "Infallible destruction" | E122 E330 E332 E333 | |
| Enum payloads and matches | "Enums and exhaustive matching" | E171 E172 E190 E193 E700 to E704 E713 E715 E752 to E754 | |
| Checks a release build may remove | "Proven check elision" | E240 to E243 E325, R004 R010 | findings 6 to 8 of the internal review |
| Allocation and capabilities | "Errors, capabilities, and allocation", "Host capability tokens" | E141 E143 E144 E160 E204 E206 E316 E325 E331 E401 | [allocator authority](../reference/allocator-authority.md) |
| Arenas and what an allocation may outlive | "Allocation domains", "Borrowed allocator authority" | E108 E172 | [arenas](../reference/arenas.md) |
| Slabs, pools and ids | "Slabs and ids" | E121 E193 E240 to E249 | [pools](../reference/pool.md) |
| Closures and what they capture | "Closures", "Escaping closures (`own fn`)" | E112 E130 E160 E183 E229 to E235 E360 E711 | |
| Tasks | "Structured tasks" | E103 E300 to E303 E306 E307 E309 E311 | |
| What tasks may share | "What tasks may share" | E172 E304 E305 | |
| Cancellation | "Cancellation tokens" | E300 E309 | |
| C imports and exports | "Native scalar C imports", "C exports" | E210 E213 E325 E410, R012 R013 | [C interop](../reference/c-interop.md) |
| Pointers, callbacks and `unsafe` | "base:c types, pointers and callbacks" | E213 E214 E215 E218 E219 E325 E370 E371 E374 E375 E377, W370 | below |
| Permissions per library | "Permissions per library" | E410 E414 | |
| Traps and call depth | "Trap reports", "Call depth", "Tests" | E712, R002 R004 R005 R006 R010 R011 R030 R031 R035 | [threat model](threat-model.md) |

Most of the rules about views and redirected slices end in **E172**; its
messages tell the cases apart.

## What SPEC.md says about `unsafe` today

From "base:c types, pointers and callbacks":

- The pointer operations `c.pointer_of`, `c.cast`, `c.read`, `c.write`,
  `c.offset`, `c.slice_from`, `c.mut_slice_from` and `c.errno` are allowed only
  inside `unsafe` (E375).
- `c.offset` is unchecked. `c.read` and `c.write` copy the bytes of one `T`,
  and no rule ties memory to a type for them.
- A view from `c.slice_from` borrows from the enclosing `unsafe` block:
  returning or storing it is E371. Indexing it keeps the bounds check.
- While such a view of `T` lives, its memory must not change through a slice of
  another type. The validity of the pointer is the author's duty.
- No exported signature mentions a pointer or `CFn` (E214), so the safe surface
  of a library is slices, owners and `extern "C" type` values.

Nothing there says when a pointer is valid, for how long, or what a write
through one may alias. The internal review lists that text as missing.

## DRAFT: aliasing and provenance in `unsafe`

> **Draft. Not in SPEC.md, not approved by the owner, not enforced by any
> check.** It is written down so that the reviewer has something concrete to
> attack and to correct. Every rule is a duty of the author of the `unsafe`
> block; breaking one is undefined behaviour, as in the C that the native
> backend emits. Where the backends do not implement a rule the same way, that
> is a finding against this draft.

**U1. Provenance.** A pointer comes from one of three sources, and may reach
only what that source names:

- `c.pointer_of(s)`: the elements of the array or slice `s`, from its first to
  one past its last;
- a foreign call: what the C function documents;
- `c.cast` and `c.offset` of a pointer: the same storage as their operand.

`c.offset` must stay inside that storage or one past its end. A pointer one
past the end must not be read or written. No pointer is made from an integer.

**U2. Lifetime.** A pointer from `c.pointer_of(s)` is valid until the first of:

- the owner behind `s` is moved, grown, replaced or destroyed;
- the scope of the place `s` names ends;
- for a slice parameter, the function returns.

The checker does not follow pointers, so nothing refuses a later use. A pointer
stored by C beyond the foreign call is valid only as long as these hold.

**U3. Writing.** `c.write` and `c.mut_slice_from` need a pointer derived with
`c.pointer_of(mut s)` or handed out by C as writable. Writing through a pointer
derived from a read-only place, a string literal or a constant is undefined,
also after `c.cast`.

**U4. Aliasing with safe names.** Safe code is compiled on the assumption that a
`mut` place has one writer and that a read-only view does not change while it
is live. Therefore, between the creation of a pointer and its last use:

- storage reached through a `MutPtr` must not be read or written through its
  safe name, or through any view of it, if either access is a write;
- two `mut` slices made by `c.mut_slice_from` must not overlap while both live;
- a `c.slice_from` view must not overlap storage that is written through
  anything else, other than `c.read` and `c.write` beside it (SPEC.md allows
  those).

**U5. Types.** `c.read` and `c.write` may reinterpret bytes (SPEC.md). A slice
from `c.slice_from` is a typed access: its memory must hold valid values of
`T`, aligned for `T`, for all `n` elements, and must have been initialised. A
`bool` byte other than 0 or 1 reads as `true` (SPEC.md); for every other type
an invalid value is undefined.

**U6. Owners.** Bytes copied with `c.read` out of an owning value do not make a
second owner. Releasing storage twice through such a copy, or forgetting an
owner by overwriting it with `c.write`, breaks the cleanup promise for safe
code and is the block's fault.

**U7. Threads and callbacks.** A pointer passed to another thread, or kept by a
callback, carries U2 and U4 with it. A callback runs only inside a foreign call
of its thread (SPEC.md); it must not touch places the caller holds as `mut`.

**U8. The border.** An `unsafe` block is sound when every safe caller, with any
arguments the checker accepts, cannot make it break U1 to U7. The `unsafe`
blocks of `base:` and `core:` are reviewed against this sentence.

Open questions for the owner: whether one-past-the-end offsets are allowed
(U1), whether Direct Wasm and the interpreter define what C leaves undefined
(they have no optimizer that uses U4), and whether U4 should name the emitted
`restrict` qualifiers.
