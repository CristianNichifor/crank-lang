# Optional references: `Option(ref T)`

Status: parked.

- Not built: everything. The owner decided on 2026-12-25 not to build it (option A below).

Look again when a real program loses speed or clarity to an index. Programs checked on 2026-12-24.
For core lookups, [an earlier note](drop-values-in-core-design.md) (proposal 3) says the same.

## Problem

`option.Option(ref Rule)` is refused as a result, and a `ref` is refused in an
enum or a record (E172). So "a reference or nothing" has no direct spelling. A
fallible result says the same:

```crank
error Missing { Rule = "no rule" }

fn find(rules: ref Buffer(Rule), name: []u8) -> Missing!ref Rule {
    for i in 0..rules.len {
        if rules[i].name[0..] == name { return ref rules[i] }
    }
    fail Missing.Rule
}
```

The caller writes `let rule = find(rules, name) catch { return }`. This works for
types that own storage, and `get` of all maps, `pool.get` and `priority_queue.peek`
in `core` have this form.

## Which programs need it

We searched `core/` and `applications/` for a returned index and for sentinels.

| Place | What it does | Would `Option(ref T)` help? |
| --- | --- | --- |
| `formatter/syntax/tree.crk`: `NONE`, used on 87 lines of the formatter | links between nodes of a tree that still changes | no: a stored reference would lock the tree. The fitting form is an enum over `Id(T)`, one `u32` (SPEC.md, "Niche enum layout") |
| `formatter/syntax/constants.crk`, `place_of` | a place in one table, used in several | no: it needs the number |
| `log_summary/main.crk`, `slot_of` | finds a service or adds it, then writes to it | no: it needs a writable result after an insert; `map.get_or_add` is that form |
| `core:bytes`, `core:framing`, `core:bitset` | `Option(usize)`: a position or a length | no: the number is the answer |

One form is really missing: **remembering a place while a loop goes on**, such as
the heaviest rule so far. `mut best = ref rules[0]` is E170, and an
`Option([]Rule)` that takes a new view in the loop is E245. Programs keep the index
and return `ref rules[best]` at the end. `Option(ref T)` alone would not change
this, because the refusal is about rebinding a view, not about its type.

Borrowed results (`E!ref T`, `E!mut T`) cover every lookup found. Views in values
add `Option([]T)`, but only for a copyable `T` (E120 otherwise).

## Is it free with the null pointer?

Nearly. `Missing!ref Rule` is a `u32` and a pointer in the emitted C: 16 bytes on a
64-bit target. An optional pointer needs 8. Rust guarantees that size for
`Option<&T>` ([std::option](https://doc.rust-lang.org/std/option/index.html#representation)),
and Zig's optional pointers have the size of a pointer
([language reference](https://ziglang.org/documentation/0.14.1/#Optional-Pointers)).
In a small C model of both forms, a call that is not inlined cost 19.5 instructions
with the pair and 17.5 with the null pointer. So the niche saves about two
instructions per such call.

## Options

| | Option | Cost | Risk |
| --- | --- | --- | --- |
| A | Keep `E!ref T` as the one form | none | a lookup without an interesting error still needs an error enum |
| B | Allow `Option(ref T)` in results and locals | a new kind of type argument, origin rules for it, a layout on every backend | two spellings of one lookup; generic code must work for values and references |
| C | Allow a local view to be bound again | the origin rules must follow a set of sources through a loop | touches the rules that closed findings 1 to 4 of the [safety review](../status/safety-review.md) |

## Recommendation

**A: do not build it.** No program in the repository needs it, and the one missing
form needs C, not B. Look at C again when a real program loses speed or clarity to
an index.

What it takes: nothing in the compiler; the entry in
[language-gaps.md](../status/language-gaps.md) then points here as a decision. For B,
start with results only and measure the null pointer layout first.
