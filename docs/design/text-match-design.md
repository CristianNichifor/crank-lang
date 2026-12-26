# `match` on text (design)

Status: built.

- Built: slices 1 to 3, on 2026-12-25. [SPEC.md](../../SPEC.md) has the rules, `crank_lang/frontend/text_match.py` the lowering.

The owner approved it on 2026-12-25. Let the literal arms of `match` be strings when the value is a `str` or a `[]u8`. It uses the arms, the `_` and the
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

That was before the form was built. `match` on bytes with ranges and lists works and is not part of it.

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
- **Value.** A `str` or a `[]u8`; a `mut []u8` parameter is read as a `[]u8`, as `==` reads it. For a `Buffer(u8)` write `match view(b)`, for a `text.Text` write `match text.as_bytes(t)`. Both work with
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
  `match` as a value, and matching an array, a `Buffer` or a `text.Text` without the view (E704, with the call as help).
- **Dead code.** A match accepts and refuses what the same chain of `if` does. The one difference is code after a match that always leaves:
  as after any other `match`, its loans count as if it could be reached (E172).

No accepted program changes its meaning: each new form is an error today.

## 4. How it is compiled

The parser turns the arms into one hidden `let` and a chain of `==`, as for numbers. Once the checker knows the type, it gives the chain
its final form. No backend, IR node or verifier changes, and nothing allocates. The value is read only until an arm is chosen, no bounds check
is left, and each body is emitted once.

- **Search.** The length is tested first. Up to two words of that length are compared one after the other; with more, one byte is read
  first, at the place where the fewest words agree. An arm of one word that always leaves stands where its word is found. The
  others get a number, and a tree over the numbers runs them and `_`.
- **Chain.** At most 8 words, at most two of one length, and an arm that needs a number: the chain stays, and each comparison tests the length first.

The 60 words of the formatter, in instructions for each lookup with the loop subtracted. "Others" are 38 names that are no word, which is what
the formatter sees most:

| | Chain of `==` | Grouped by length, as written by hand | `match` on text |
| --- | --- | --- | --- |
| Native, release | 26 | 39 | **25** |
| Native, others | 34 | 59 | **23** |
| Clang Wasm | 71 | 72 | **59** |
| Clang Wasm, others | 80 | 81 | **51** |
| Direct Wasm | 1,335 | 372 | **138** |
| Direct Wasm, others | 2,667 | 658 | **122** |
| Interpreter, loop included | 4.1 million | 2.0 million | **1.7 million** |

One shape does not suit every backend for small tables. With 3 to 7 words of one length, reading a byte first costs Clang Wasm 3 to 10
instructions more than comparing them all, saves native up to 16 (4 words cost 2 more) and saves Direct Wasm 39 to 161. With 9 words
every backend gains. A target of its own for the lowering would need two forms of one program, so all backends take the search. A binary
search over the lengths was slower on Clang Wasm (44 to 34 for 12 words), which makes a switch of tests in sequence.

## 5. Tools and compile cost

- **Formatter in Python:** no change was needed. Its reference is the parser.
- **Formatter in Crank:** `choice` and `literals` in `syntax/parser.crk` accept a string and refuse the same mixtures.
  The duplicate check belongs to the checker and not there.
- **Editor server:** the action for missing arms offers `_` (E702). Everything else sees an ordinary `if` chain.
- **Coverage** counts arms as for numbers. The hidden conditions of three or more literals in one arm were counted as branches, also for numbers; now none is.
- **Compile cost**, measured with the prototype: one more token test for each `match`. Checking the 60 words as a chain and as grouped code cost the same (2.14 billion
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

Result:

- 772 programs of the repository that build and use no text arm give identical C and Direct Wasm, and 1,783 refused ones the same first error.
- `tools/checks/text_match_programs.py` compares random programs with the same chain of `if`: 9,041 functions accepted by both, 4,959 refused by both
  with one code, no difference. 565 of a second set printed the same on all backends, native with the address sanitizer.
- 22 of the 24 chains use the form. The two left are in `formatter/syntax/parser.crk`, where an arm holds one or two words and a longer body.
- The formatter takes 1.8% fewer native instructions on 232 files and its Direct Wasm module is 4.4% smaller.

## 8. Decisions

The owner approved slices 1 to 3 on 2026-12-25, for `[]u8` as well as `str`. [Texts on enum variants](enum-text-design.md) stay parked
until a second program needs the way from variant to text.
