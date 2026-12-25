# Errors that carry data (design)

Status: partly built.

- Built: step 1 on all four backends (#331), SPEC.md "Errors that carry data". Its first consumer,
  `applications/formatter`, uses it for the text of every fault.
- Not built: step 2, more than 8 bytes. It waits for a program that needs it.

Agreed 2026-12-24. It answers TE-3 of [typed errors](typed-errors-design.md), which postponed this
until there was a measured consumer. Costs are estimates unless marked as measured or as seen in the
output.

**Design.** A variant of an error enum may have named fields of plain data. A failed call already leaves
the place of its result unused, so up to 8 bytes can travel there. Step 1 stops at that size; step 2 lifts the limit, and
no program changes its meaning by that. Enums without such a variant keep their form and their code.

## 1. Why now

The formatter written in Crank is the consumer. A parser must say *where* it failed and *what* it expected:

```text
fail blame(mut p, token, refusal.Refusal.Expected)     // written today
fail refusal.Refusal.Expected { token, wanted }        // proposed
```

- Its author counted 95 failures that go through a helper which stores the place in the parser first. Three functions
  also copy the place out and back in a `catch`.
- Nothing enforces the helper. A plain `fail` compiles and reports the place of an earlier token.
- Its messages say "unexpected text" and not what was expected.
- The pattern is not new: `core:parse` has `DecimalDetail`, and `config_check` keeps a `fault` in its cursor.

## 2. The language change

```text
error Refusal {
    include mem.Error,
    TooDeep = "nesting is too deep",
    Expected { token: u32, wanted: Word } = "unexpected text",
}

fn expect(p: mut Parser, wanted: Word) -> Refusal!void {
    if word(p) != wanted { fail Refusal.Expected { token: p.at, wanted } }
    p.at += 1
}

expect(mut p, Word.Colon) catch |why| {
    match why {
        Refusal.Expected { token, wanted } { report(token, wanted) }
        Refusal.TooDeep { report_depth() }
        Refusal.OutOfMemory { fail why }
    }
}
```

The forms are those that enums have today: `Variant { field: T }`, a literal with every field once, and an arm that names every
field or writes `field: _`.

- **Fields** are integers, floats, `bool`, or enums without payload. No text, view, buffer, record or owner: an error
  then never needs cleanup, borrows nothing and is freely copied.
- **Size** is no part of the language rule. Step 1 accepts at most 8 bytes for each variant and says so in its message.
  `usize` counts as 8 on every target, so a program is not accepted for Wasm and refused for native. Until step 2, a position
  beside another field is therefore a `u32`. An enum counts as 4: a stored one takes 8 bytes, but in the error it is
  packed to its tag. Section "Errors that carry data" of SPEC.md has the exact layout.
- **`fail`** without the fields is E190, as for any enum. That is the gain: the place cannot be forgotten.
- **Message.** It stays static. `error_message(e)` and `error_name(e)` ignore the data. An error that leaves
  `main` prints the message only.
- **`include` and `try`** carry the data along. The code gets its offset as today; the data is unchanged.
- **`==`** compares the variant and its fields, as for enums.
- **C callers** get the code, as today. The data does not cross the boundary, and the generated header says so.
- **Unchanged:** no wrapped errors, no traces, no allocation, no conversion that runs user code.

## 3. How it is stored and returned

A result is a value or an error, never both, so the two share their place.

| Backend | Result of a call today | With data |
| --- | --- | --- |
| Native, value up to 64 bits | two registers, value and code (seen in the C) | the value register holds the data after a failure |
| Native, larger value | through memory, code and value | data lies where the value would be |
| Clang Wasm, value up to 32 bits or `void` | one `i64`, code and value | the path of 64-bit values, for these enums only |
| Direct Wasm | code as result, value in a global | the global holds the data |
| Interpreter | the enum value | the enum value with its fields |

- **Success**, measured on a recursive list parser (user instructions for each parse, data against detail record): native
  879 against 931, Direct Wasm 2928 against 2999, Clang Wasm 1453 against 1378, since these results return through memory there.
  `E!void` needs a second register for these enums. One native case costs more: a value of three `u32` no longer fits two
  registers, 134 instead of 96 instructions for four nested calls.
- **Failure** writes one register more.
- **A stored `E!T`** grows only when T is smaller than the data or less strictly aligned.
- **A caught `e`** grows from 4 to at most 16 bytes, or 20 with two enum fields, for these enums only. It is not packed.
- **Step 2, more than 8 bytes:** the caller passes the address of a place for the data, and only `fail` writes it. That is the
  detail record of today, but the compiler passes it and it cannot be forgotten. A call that succeeds pays for
  one more argument, for these enums only. A value shared by all calls would cost nothing, but a deferred call
  that fails on the way out would overwrite it.
- **Including** an enum with data makes the outer enum one with data. The API listing should show that.

## 4. Alternatives

| | Why not |
| --- | --- |
| Keep the detail record | Works, and stays right for large details. Can be forgotten, and each function on the way needs the parameter |
| A guide and a helper in `core` | No language change, but it still cannot be enforced |
| Any payload, as in Rust | Results grow on the success path, and an error can own memory that `try` must free |
| A permanent limit of 8 bytes | Simple to build, but the programmer meets a limit that only the compiler explains |
| A list of problems in `core` | Not instead of this but beside it: a compiler reports many mistakes with full text. The second program of the plan tries it |

## 5. Slices and limits

1. Parser, checker, interpreter and `match`, with reject tests. Behind an error on the other backends.
2. Native and both Wasm backends, equal to the interpreter in the corpus.
3. The formatter moves to it and compares message texts with `crank fmt`. This ends step 1.
4. Step 2: larger data through a hidden argument, once a program needs it.

Bars: programs without such an enum give identical C and Wasm; no budget is raised; a parser that succeeds takes no more
instructions on native than with the detail record. If the third fails, stop after slice 1 and report.

The library keeps its enums. Adding data to a variant there breaks every `match` on it, so each case is a decision of its own.

## 6. Decisions

| Id | Decided 2026-12-24 |
| --- | --- |
| ED-1 | Build step 1, after the borrow fixes are merged |
| ED-2 | 8 bytes is the limit of step 1 and not of the language |
| ED-3 | Built as recommended: an error that leaves `main` prints its static message only. The owner has not confirmed it |
