# `match` on text (design)

Status: proposal.

- Not built: everything. A throwaway prototype ran on all four backends; it is not in the tree.

**Recommendation: build it.** Let the literal arms of `match` be strings when the value is a `str` or a `[]u8`. It uses the arms, the `_` and the
lowering that numbers already have. It finds a word that is listed twice, which is silently dead today, and it removes the
grouping by length that programs do by hand. It ranks as a convenience, but it is cheap: size M in all.

Written 2026-12-25 on e8d952d63. It takes up an unmerged proposal of 2026-12-24 (commit d20a9f665) with new counts and measurements.
The owner parked that proposal and preferred [texts on enum variants](enum-text-design.md) until programs gave evidence.

## 1. What holds today

```text
match text { "fn" { ... } _ { ... } }   // E002 Expected an identifier
match name { _ { ... } }                // name is a str: E704
if t == "a" { return 1 }  if t == "b" { return 2 }  if t == "a" { return 3 }   // accepted: the last one is dead
```

The gap is unchanged. `match` on bytes with ranges and lists works and is not part of it.

## 2. Evidence

Measured over the syntax tree of `applications/`, `core/` and `base/`:

- 299 comparisons of a text with a literal, 298 of them in applications, 39 in their tests.
- 24 chains test one text against three or more words: 139 comparisons in 15 files. These become a `match`.
- 73 of the 139 stand in `formatter/syntax/words.crk`. The other 66 are spread over 16 chains in 14 files of 9 applications: options, commands, keys.
- 16 comparisons in chains of two words, and all single ones, read as well or better with `if`. They are not counted as a gain.
- `core/` has one comparison and no chain. The library does not need the form.

```text
// formatter/syntax/words.crk, of_name: 84 lines to 65
match text.len {                                  match text {
    2 {                                               "as" { return Word.As }
        if text == "as" { return Word.As }            "fn" { return Word.Fn }
        if text == "fn" { return Word.Fn }            ...
        ...                                           _ { return Word.Other }
    }                                             }
    ...

// doc_site/site/template.crk, slot_of: 8 lines to 10
match name {
    "title" { return Slot.Title }
    "site" { return Slot.Site }
    ...
    _ { return Slot.Text }
}

// search/options.crk, the end of a longer chain: 4 lines to 6, inside an else
match word {
    "--" { only_text = true }
    "--count", "-c" { count = true }
    "--name", "-n" { wants_name = true }
    _ { fail Error.Usage }
}
```

**The form does not save lines** outside the formatter: a short chain grows by two or more. The gain is the check for a repeated word, one
evaluation of the value, and speed without grouping by hand.

## 3. The rules

- **Grammar.** Where an arm may start with a number, it may start with a string literal. One arm may list several: `"--name", "-n" { ... }`.
- **Value.** A `str` or a read-only `[]u8`. For a `Buffer(u8)` write `match view(b)`, for a `text.Text` write `match text.as_bytes(t)`. Both work with
  the prototype. The value is evaluated once.
- **`_` is required** (E702) and comes last (E700). No list of texts is complete.
- **A text listed twice** is E701, also when it is spelled with other escapes: `"a"` and `"\x61"`.
- **Mixing** texts with numbers, ranges or variants is E701. A text arm for a value of another type is E701.
- **Comparison** is that of `==`: byte by byte, with no ignored case, no Unicode normalisation and no locale. `""` is allowed.
- **Order.** The texts of a match differ, so at most one arm fits and the order of arms has no meaning.
- **Borrowing.** The value is read only until an arm is chosen. The arm may then change or move what it was read from.
- **Ownership, cleanup, leaving.** Arms are ordinary blocks, as in a `match` on numbers. `defer`, `fail`, `return` and moves keep their rules. A
  match whose arms all leave counts as leaving.
- **Stays refused:** `match borrow` on text, ranges, prefixes, guards, names bound to a part of the text, a named constant as an arm,
  `match` as a value, and matching a `Buffer` or `text.Text` without the view (E704, with the call as help).

No accepted program changes its meaning: each new form is an error today.

## 4. How it is compiled

The parser already turns a `match` on numbers into one hidden `let` and a chain of tests. Text arms take the same way with `==`. No
backend, IR node or verifier changes, and nothing allocates.

The plain chain is not enough everywhere. The 60 words of the formatter, looked up 80,000 times or more (instructions for each
word, loop subtracted):

| | Chain of `==` | Grouped by length, as written by hand |
| --- | --- | --- |
| Native, release | **25** | 45 |
| Clang Wasm | 78 | 79 |
| Direct Wasm | 2,217 | **492** |

Clang builds a good search from the plain chain. Direct Wasm compares word after word, and so does the interpreter. So the lowering should test
the length once, compare only the words of that length, and run the arm that belongs to the word found. Each body is still emitted once.
Whether one shape is best on all backends is open; slice 2 decides it by measurement.

**Prototype (throwaway, in a copy of the compiler):** 17 changed lines in one file gave the plain chain, E701 and E702. Programs
with several words in one arm, `""`, escapes, a `str`, a `Buffer`, a `text.Text` and an arm that changes the matched buffer gave
the right results on the interpreter, native, Clang Wasm and Direct Wasm.

## 5. Tools and compile cost

- **Formatter in Python:** no change was needed in the prototype. Its reference is the parser.
- **Formatter in Crank:** `choice` and `literals` in `syntax/parser.crk` must accept a string and refuse the same mixtures.
  The duplicate check belongs to the checker and not there.
- **Editor server:** the action for missing arms should offer `_`. Everything else sees an ordinary `if` chain.
- **Coverage** counts arms as for numbers.
- **Compile cost:** one more token test for each `match`. Checking the 60 words as a chain and as grouped code cost the same (2.14 billion
  instructions each, start-up included).

## 6. The case against, and the alternatives

- **It is a second way to write `if text == "a"`.** True, and `match` on numbers is that already. The rule for readers: one or two
  words are an `if`, a table is a `match`. No tool enforces it.
- **Texts on enum variants would do more.** `enum Key { Target = "target" }` gives both directions and makes the compiler ask for a forgotten
  variant. It fits the pure tables: `words.crk`, `plan/read.crk`, `slot_of`. It does not fit options, where an arm sets a flag or reads
  the next word, and only the type checker needed the way from variant to text (12 words). The two do not exclude each other.
- **A table in the library** works today, but a constant array and an enum are two lists that must agree.
- **A warning for a repeated comparison** would catch the dead arm without syntax. It would have to prove that nothing between the tests changes the text.

## 7. Slices

| Slice | Size | Tests |
| --- | --- | --- |
| 1. Parser, checker, both formatters, editor action, SPEC.md | S to M | accept: the prototype's programs on four backends. Refuse: a repeated text, also by escapes; no `_`; `_` not last; mixtures; a text arm for a number; `match borrow`; a `Buffer` without `view` |
| 2. Search by length for Direct Wasm and the interpreter | M | the table above as a benchmark: no more instructions than the version by hand on any backend; several words of different length in one arm; the body emitted once |
| 3. Use it in the 24 chains | S | identical output; `words.crk` loses its grouping; no budget raised |

Programs without the form must give identical C and Wasm in each slice. Slice 3 waits for slice 2, or the formatter gets slower on Direct Wasm.

## 8. Questions for the owner

1. Build it? **Recommended: yes**, slices 1 and 2 together.
2. `[]u8` as well as `str`? **Recommended: yes.** Nearly all chains work on `[]u8`.
3. Keep texts on enum variants parked? **Recommended: yes**, until a second program needs the way from variant to text.
